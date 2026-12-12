"""Build, audit, and exercise NuGet packages containing accepted native assets."""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from contextlib import ExitStack
from pathlib import Path, PurePosixPath

from . import artifacts, distribution, windows
from . import dotnet as dotnet_tools
from .artifacts import build_lock, canonical_relative, file_sha256, hashes, stage_file, write_json
from .c_headers import prepare_generated
from .manifest import manifest_path, read_section
from .native_plan import ffi_product
from .workspaces import temporary_workspace
from .xcframework import xcframework

_PACKAGE_CHUNK_BYTES = 256 * 1024
_WINDOWS_PREFIX_OVERLAP = len(b"a:\\users\\") - 1
_WINDOWS_USER_PATH = re.compile(
    rb"[a-z]:\\users\\(?:[^\\\x00]+(?P<end>\\)|(?P<partial>[^\\\x00]*)\Z)"
)
_WINDOWS_USER_END = re.compile(rb"[\\\x00]")
_ANALYZER_SETTINGS = (".editorconfig", ".globalconfig")
_PROJECT_SETTINGS = (
    *_ANALYZER_SETTINGS,
    "Directory.Build.props",
    "Directory.Build.targets",
    "Directory.Packages.props",
    "Directory.Build.rsp",
)
_PROJECT_SETTINGS_NAMES = {name.casefold() for name in _PROJECT_SETTINGS}
_MANAGED_SOURCE_SUFFIXES = {".cs", ".csproj", ".props", ".targets"}
_MANAGED_OUTPUT_DIRECTORIES = {".native-build", "bin", "obj"}
_MANAGED_PACKAGE_OUTPUTS = {
    "BuiltProjectOutputGroup": ".dll",
    "DocumentationProjectOutputGroup": ".xml",
}
_NATIVE_PACKAGE_RUNTIMES = (*distribution.DEFAULT_NUGET_RUNTIMES, "win-arm64")


def retained_notice_files(directory, archive_prefix):
    """Select retained notices under the SDK's declared package directory."""
    directory = Path(directory)
    return {
        f"{archive_prefix}/{path.relative_to(directory).as_posix()}": path
        for path in artifacts.files(directory)
        if path.name not in {".DS_Store", "registry-notices.json"}
    }


class _PackageMaterialScan:
    def __init__(self, markers):
        self.markers = markers
        self.overlap = max(_WINDOWS_PREFIX_OVERLAP, max(map(len, markers), default=0) - 1)
        self.tail = b""
        self.pending_user = None

    def found_in(self, data):
        window = self.tail + data.lower()
        start = len(self.tail)
        self.tail = window[-self.overlap :]
        if any(marker in window for marker in self.markers):
            return True

        # A Windows username may be arbitrarily long. Remember whether it has
        # any bytes, rather than retaining the unmatched username across reads.
        if self.pending_user is not None:
            delimiter = _WINDOWS_USER_END.search(window, start)
            if delimiter is None:
                self.pending_user |= bool(data)
                return False
            if delimiter[0] == b"\\" and (self.pending_user or delimiter.start() > start):
                return True
            self.pending_user = None

        match = _WINDOWS_USER_PATH.search(window, max(0, start - _WINDOWS_PREFIX_OVERLAP))
        if match is None:
            return False
        if match["end"] is not None:
            return True
        self.pending_user = match.start("partial") != match.end("partial")
        return False


def _audit_package_member(archive, name, sources, markers, expected_digest):
    scanner = _PackageMaterialScan(markers)
    private = b"" in markers
    mismatch = ValueError("Packaged bytes differ from the accepted input: " + name)
    digest = hashlib.sha256() if expected_digest is not None else None
    with archive.open(name) as member, ExitStack() as source_files:
        comparisons = []
        for source in sources:
            try:
                comparisons.append(source_files.enter_context(Path(source).open("rb")))
            except OSError as error:
                comparisons.append(error)

        def compare(data, count):
            for index, source in enumerate(comparisons):
                if isinstance(source, Exception):
                    continue
                try:
                    if source.read(count) != data:
                        comparisons[index] = mismatch
                except OSError as error:
                    comparisons[index] = error

        # Drain the ZIP stream even after a rejection so CRC failures still
        # take precedence over policy or retained-input failures.
        while chunk := member.read(_PACKAGE_CHUNK_BYTES):
            if digest is not None:
                digest.update(chunk)
            if not private:
                private = scanner.found_in(chunk)
                if not private:
                    compare(chunk, len(chunk))
        if private:
            raise ValueError("Private path/material in package member: " + name)
        compare(b"", 1)
        for comparison in comparisons:
            if isinstance(comparison, Exception):
                raise comparison
        if digest is not None and digest.hexdigest() != expected_digest:
            raise mismatch


def audit_package(
    package,
    *,
    expected_files=None,
    expected_sha256=None,
    runtime_files=None,
    expected_runtime_members=None,
    expected_dependencies=None,
    forbidden_suffixes=(".pdb", ".cs", ".rs", ".py"),
    forbidden_names=("registry-notices.json",),
    forbidden_markers=(
        b"/users/",
        b".codex/",
        b".codex\\",
        b"-----begin private key",
        b"-----begin openssh private key",
    ),
    forbidden_nuspec_elements=("repository", "projectUrl"),
):
    """Check package content and optional exact runtime members against source bytes.

    expected_files maps archive paths to retained files (notices, documentation,
    etc.). expected_sha256 binds member content to already staged inputs.
    runtime_files additionally forbids any unselected runtimes/ members. When
    using accepted digests alone, pass expected_runtime_members for the exact
    runtime inventory.
    Stream binary/data members while retaining exact comparisons. Parse .nuspec
    XML as before. Return the package's SHA-256; errors never include member data.
    """
    package = Path(package)
    if runtime_files is not None:
        if expected_runtime_members is not None:
            raise ValueError("Select runtime files or runtime member names")
        expected_runtime_members = runtime_files
    before = file_sha256(package)
    forbidden_tags = {name.casefold() for name in forbidden_nuspec_elements}
    markers = tuple(marker.lower() for marker in forbidden_markers)
    expected_sha256 = expected_sha256 or {}
    selected_sources = {}
    for selected in (expected_files or {}, runtime_files or {}):
        for member, source in selected.items():
            selected_sources.setdefault(member, set()).add(os.fspath(source))
    with zipfile.ZipFile(package) as archive:
        entries = archive.infolist()
        # Validate the ZIP spelling before zipfile or the consumer normalizes it.
        # Windows and default macOS volumes can alias names that differ only by case.
        seen = set()
        for entry in entries:
            original = entry.orig_filename
            name = original.removesuffix("/")
            if (
                "\\" in original
                or "\x00" in original
                or any(
                    part in ("", ".", "..") or ":" in part or part.endswith((".", " "))
                    for part in name.split("/")
                )
            ):
                raise ValueError("Invalid package member path: " + repr(original))
            key = name.casefold()
            if key in seen:
                raise ValueError("Duplicate or aliased package member: " + repr(original))
            seen.add(key)
        files = {entry.filename for entry in entries if not entry.is_dir()}
        if expected_runtime_members is not None:
            actual = {name for name in files if name.casefold().startswith("runtimes/")}
            if actual != set(expected_runtime_members):
                raise ValueError("Package runtime assets differ from the selected set")
        if (
            expected_dependencies is not None
            and sum(name.lower().endswith(".nuspec") for name in files) != 1
        ):
            raise ValueError("Expected one NuGet package manifest")
        for name in files:
            if (
                name.lower().endswith(tuple(suffix.lower() for suffix in forbidden_suffixes))
                or PurePosixPath(name).name in forbidden_names
            ):
                raise ValueError("Forbidden package member: " + name)
            sources = selected_sources.get(name, ())
            digest = expected_sha256.get(name)
            if not name.lower().endswith(".nuspec"):
                _audit_package_member(archive, name, sources, markers, digest)
                continue

            # Keep the existing XML parse and malformed-metadata behavior.
            data = archive.read(name)
            if _PackageMaterialScan(markers).found_in(data):
                raise ValueError("Private path/material in package member: " + name)
            metadata = ET.fromstring(data)
            if any(
                element.tag.rsplit("}", 1)[-1].casefold() in forbidden_tags
                for element in metadata.iter()
            ):
                raise ValueError("Forbidden package metadata in: " + name)
            if expected_dependencies is not None:
                dependencies = sorted(
                    (item.get("id", ""), item.get("version", ""))
                    for item in metadata.findall("./{*}metadata/{*}dependencies//{*}dependency")
                )
                if dependencies != expected_dependencies:
                    raise ValueError("Packaged dependencies differ from the managed project")
            if (digest is not None and hashlib.sha256(data).hexdigest() != digest) or any(
                data != Path(source).read_bytes() for source in sources
            ):
                raise ValueError("Packaged bytes differ from the accepted input: " + name)
        for member in selected_sources.keys() | expected_sha256.keys():
            if member not in files:
                raise ValueError("Packaged bytes differ from the accepted input: " + member)
    if file_sha256(package) != before:
        raise ValueError("Package changed during inspection")
    return before


def package_snapshot(package, *, runtimes, staged=None):
    """Read an accepted package and receipt, optionally copying both to private staging."""
    package = Path(package).absolute()
    distribution.validate_package_names([package.name])
    receipt_path = package.with_suffix(".nupkg.json")
    package = distribution.ordinary_file(package.parent, package.name)
    receipt_bytes = distribution.ordinary_file(receipt_path.parent, receipt_path.name).read_bytes()
    receipt = json.loads(receipt_bytes)
    mismatch = f"NuGet package differs from its accepted receipt: {package.name}"
    if (
        not isinstance(receipt, dict)
        or receipt.get("package") != package.name
        or receipt.get("runtimes") != list(runtimes)
    ):
        raise ValueError(mismatch)
    if staged is None:
        checksum = file_sha256(package)
    else:
        if staged.name != package.name:
            raise ValueError("A staged NuGet package must retain its filename")
        with package.open("rb") as source, staged.open("xb") as output:
            checksum = artifacts.copy_sha256(source, output)
    if receipt.get("sha256") != checksum:
        raise ValueError(mismatch)
    if staged is not None:
        with staged.with_suffix(".nupkg.json").open("xb") as output:
            output.write(receipt_bytes)
    return checksum, receipt_bytes


def _publish_packages(snapshot, destination, runtimes):
    targets = {destination / package.name: accepted for package, accepted in snapshot.items()}
    files = [
        (source, destination / source.name)
        for package in snapshot
        for source in (package, package.with_suffix(".nupkg.json"))
    ]

    def verify():
        for target, accepted in targets.items():
            if package_snapshot(target, runtimes=runtimes) != accepted:
                raise ValueError(
                    f"NuGet package or receipt changed during publication: {target.name}"
                )

    artifacts.publish_files(files, verify)
    return tuple(targets)


def publish_package_set(packages, destination, *, runtimes):
    """Publish verified packages and their original receipts together under the feed lock."""
    packages = tuple(map(Path, packages))
    distribution.validate_package_names([package.name for package in packages])
    destination, runtimes = Path(destination), tuple(runtimes)
    distribution.validate_nuget_request(runtimes)
    runtimes = sorted(runtimes)
    with build_lock(destination), temporary_workspace(destination, prefix="packages-") as stage:
        snapshot = {
            stage / package.name: package_snapshot(
                package, runtimes=runtimes, staged=stage / package.name
            )
            for package in packages
        }
        return _publish_packages(snapshot, destination.resolve(), runtimes)


def _publish_package(archive, destination, receipt):
    if archive.is_symlink() or not archive.is_file():
        raise ValueError("Package publication requires an ordinary staged package")
    staged_record = archive.with_suffix(".nupkg.json")
    write_json(staged_record, receipt)
    try:
        accepted = package_snapshot(archive, runtimes=receipt["runtimes"])
    except ValueError as error:
        raise ValueError("Package changed after inspection; no package was replaced.") from error
    if json.loads(accepted[1]) != receipt:
        raise ValueError("Package changed after inspection; no package was replaced.")
    _publish_packages({archive: accepted}, destination, receipt["runtimes"])


_MAX_NATIVE_RECEIPT_BYTES = 16 * 1024 * 1024


def _native_receipt_bytes(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Native verification requires an ordinary receipt file")
    with path.open("rb") as receipt:
        data = receipt.read(_MAX_NATIVE_RECEIPT_BYTES + 1)
    if len(data) > _MAX_NATIVE_RECEIPT_BYTES:
        raise ValueError("Native receipt exceeds the size limit")
    return data


def _verified_package_libraries(native, runtimes, windows_output_root, windows_source_inputs):
    root = native.root.resolve()
    libraries, receipt_paths, accepted = {}, {}, {}

    # The macOS and Windows native producers use this same checkout lock.
    with build_lock(native.root / ".native-build"):
        for rid in runtimes:
            macos = rid.startswith("osx-")
            if macos:
                directory = native.artifact / "macos-arm64_x86_64" / (native.module + ".framework")
                inventory_root = root
                receipt_path = native.receipt
                library = directory / native.module
                filename = "lib" + native.library + ".dylib"
            else:
                architecture = rid.removeprefix("win-")
                directory, _ = windows._output(native, architecture, windows_output_root)
                inventory_root = directory.resolve()
                receipt_path = directory / "native-build.json"
                filename = native.library + ".dll"
                library = directory / filename
            # Both macOS RIDs use the same verified universal framework.
            if receipt_path not in accepted:
                raw = _native_receipt_bytes(receipt_path)
                record = json.loads(raw.decode("utf-8"))
                binary = library.resolve(strict=True)
                if not binary.is_file() or not binary.is_relative_to(directory.resolve()):
                    raise ValueError("Native library must stay inside its verified artifact")
                if macos:
                    native._verify_receipt(record, inspect_native=sys.platform == "darwin")
                else:
                    windows._verify_receipt(
                        native, directory, architecture, record, source_inputs=windows_source_inputs
                    )
                if _native_receipt_bytes(receipt_path) != raw:
                    raise ValueError("Native receipt changed during verification")
                if library.resolve(strict=True) != binary:
                    raise ValueError("Native library changed during verification")
                digest = record["outputs"].get(binary.relative_to(inventory_root).as_posix())
                if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                    raise ValueError("Native receipt does not identify the verified library bytes")
                accepted[receipt_path] = hashlib.sha256(raw).hexdigest(), digest
            libraries[rid] = (library, filename, accepted[receipt_path][1])
            receipt_paths[rid] = receipt_path
    return libraries, receipt_paths, {path: values[0] for path, values in accepted.items()}


def _managed_package_inputs(result, root):
    framework = result["Properties"]["TargetFramework"]
    package_id = result["Properties"]["PackageId"]
    if not re.fullmatch(r"net[0-9]+\.[0-9]+", framework) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]*", package_id
    ):
        raise ValueError("Select a managed SDK package with one target framework")
    inputs = {}
    for group, extension in _MANAGED_PACKAGE_OUTPUTS.items():
        items = result["Items"][group + "Output"]
        if len(items) != 1:
            raise ValueError("Expected one managed package output: " + group)
        member = items[0]["TargetPath"]
        source = Path(items[0]["FinalOutputPath"])
        if (
            Path(member).name != member
            or not member.endswith(extension)
            or not source.is_absolute()
            or not source.resolve().is_relative_to(root.resolve())
        ):
            raise ValueError("Invalid managed package output: " + group)
        inputs[f"lib/{framework}/{member}"] = source
    dependencies = sorted(
        (item["Identity"], item.get("Version", "")) for item in result["Items"]["PackageReference"]
    )
    return package_id, inputs, dependencies


def _prepare_macos_library(source, path, rid):
    """Select a single architecture and sign its staged standalone dylib."""
    if sys.platform != "darwin":
        raise ValueError("Package macOS native assets on macOS to sign detached libraries")
    architecture = {"osx-arm64": "arm64", "osx-x64": "x86_64"}[rid]
    path.parent.mkdir(parents=True, exist_ok=True)
    lipo = ["/usr/bin/xcrun", "lipo"]
    subprocess.run([*lipo, str(source), "-thin", architecture, "-o", str(path)], check=True)
    subprocess.run(
        ["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(path)],
        check=True,
    )
    subprocess.run(
        ["/usr/bin/codesign", "--verify", "--strict", "--all-architectures", str(path)],
        check=True,
    )
    if subprocess.check_output([*lipo, "-archs", str(path)], text=True).split() != [architecture]:
        raise ValueError(f"Staged macOS library must contain only the {architecture} slice")


def _checkout_parents(root, path):
    parents = []
    if ".." not in path.parts:
        for parent in path.parents:
            # Allow an alias for the checkout itself, such as /var on macOS.
            if parent == root or (not parent.is_relative_to(root) and parent.resolve() == root):
                return [*parents, parent]
            if parent.is_symlink() or parent.is_junction():
                break
            parents.append(parent)
    raise ValueError(f"Managed source must use an ordinary path inside the SDK checkout: {path}")


def _managed_file(path, *, optional=False):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        if optional:
            return False
        raise
    if not stat.S_ISREG(mode):
        raise ValueError(f"Managed build input must be an ordinary file: {path}")
    return True


def _managed_sources(root, project, input_files, package_files, nuget_config):
    sources = {project, nuget_config, *input_files}
    settings = {root / "global.json"}
    for source in sources:
        parents = _checkout_parents(root, source)
        _managed_file(source)
        suffix = source.suffix.casefold()
        if suffix == ".csproj" or source == project:
            names = _PROJECT_SETTINGS
        elif suffix == ".cs":
            # Compiler settings also apply to declared files linked from another directory.
            names = _ANALYZER_SETTINGS
        else:
            continue
        settings.update(parent / name for parent in parents for name in names)

    paths = [*sources, *package_files.values()]
    for directory, subdirectories, names in project.parent.walk():
        # Generated output is excluded from both snapshots; don't traverse it.
        subdirectories[:] = [
            name for name in subdirectories if name not in _MANAGED_OUTPUT_DIRECTORIES
        ]
        for name in subdirectories:
            path = directory / name
            if path.is_junction():
                raise ValueError(f"Managed project directory must not be linked: {path}")
        for name in names:
            path = directory / name
            if name not in _MANAGED_OUTPUT_DIRECTORIES and (
                path.is_junction() or (path.is_symlink() and path.is_dir())
            ):
                raise ValueError(f"Managed project directory must not be linked: {path}")
            if (
                path.suffix.casefold() in _MANAGED_SOURCE_SUFFIXES
                or name.casefold() in _PROJECT_SETTINGS_NAMES
            ):
                _managed_file(path)
                paths.append(path)
    paths.extend(path for path in settings if _managed_file(path, optional=True))
    return hashes(paths, root)


def pack_native_cli(
    pack,
    argv=None,
    *,
    runtimes=distribution.DEFAULT_NUGET_RUNTIMES,
    require_all=False,
    package_sources=False,
    multiple=False,
):
    """Run an SDK packer with the standard distribution arguments.

    `pack` receives the selected runtimes and returns the verified package path.
    If package_sources is enabled, it also receives a `sources` keyword argument.
    If multiple is enabled, `pack` returns the ordered package paths and --result is required.
    """
    parser = argparse.ArgumentParser(description=pack.__doc__, allow_abbrev=False)
    parser.add_argument("--runtime", action="append", required=True, choices=runtimes)
    parser.add_argument(
        "--result", type=Path, required=multiple, help="Write verified filenames to a new file"
    )
    if package_sources:
        parser.add_argument("--package-source", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        canonical_result = distribution.validate_nuget_request(args.runtime, args.result)
    except ValueError as error:
        parser.error(str(error))
    if require_all and set(args.runtime) != set(runtimes):
        parser.error("Select all package runtimes: " + ", ".join(runtimes))

    options = {"sources": args.package_source} if package_sources else {}
    packed = pack(args.runtime, **options)
    if multiple:
        packages = tuple(map(Path, packed))
        distribution.write_nuget_results(packages, args.result, canonical_result)
        return packages
    package = Path(packed)
    distribution.write_nuget_results((package,), args.result, canonical_result)
    return package


def native_package_product(root, runtimes, *, environment=None, verify_headers=False):
    """Prepare declarations and select the native inputs for a single-product SDK."""
    runtimes = tuple(runtimes)
    if not runtimes or set(runtimes) - set(_NATIVE_PACKAGE_RUNTIMES):
        raise ValueError("Select at least one supported native package runtime")
    windows_only = all(rid.startswith("win-") for rid in runtimes)
    if not (verify_headers and windows_only):
        prepare_generated(root, env=environment, verify=verify_headers)
    return ffi_product(root) if windows_only else xcframework(root)


def native_package_project(root, settings):
    """Select the SDK's standard project from its NuGet consumer declaration."""
    package = settings.get("package_id") if isinstance(settings, dict) else None
    if not isinstance(package, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", package):
        raise ValueError("Declare a NuGet package identifier in checks.nuget.package_id")
    project = distribution.ordinary_file(
        root.resolve(strict=True), f"bindings/dotnet/src/{package}/{package}.csproj"
    )
    return package, project


def native_package_files(root, *, notice_prefix="licenses"):
    """Select the SDK's standard license, package readme and retained notice files."""
    return {
        "LICENSE": root / "LICENSE",
        "README.md": root / "bindings/dotnet/README.md",
        **retained_notice_files(root / "ThirdParty", notice_prefix),
    }


def pack_declared(root, runtimes, *, environment=None, native=None, manifest=None, sources=()):
    """Pack the SDK's declared single-product managed and native assets."""
    root = Path(root).resolve(strict=True)
    runtimes = tuple(runtimes)
    distribution.validate_nuget_request(runtimes)
    if set(runtimes) - set(distribution.DEFAULT_NUGET_RUNTIMES):
        raise ValueError("Select osx-arm64, osx-x64 or win-x64 for native NuGet packaging")

    if manifest is None:
        manifest = manifest_path(root, "distribution").relative_to(root)
    plan_file = distribution.ordinary_file(root, manifest)
    checks_file = manifest_path(root, "checks")
    inputs = {
        distribution.ordinary_file(root, path)
        for path in (Path("mise.toml"), checks_file.relative_to(root), plan_file.relative_to(root))
    }
    selected_inputs = hashes(inputs, root)
    packaging = distribution.load_plan(root, manifest).get("nuget", {})
    if "native" not in packaging:
        raise ValueError("Declare nuget.native = true to pack a single native product")
    supported = distribution.DEFAULT_NUGET_RUNTIMES
    if packaging.get("require_all") and set(runtimes) != set(supported):
        raise ValueError("Select all package runtimes: " + ", ".join(supported))

    package, project = native_package_project(root, read_section(root, "checks").get("nuget"))
    if native is None:
        native = native_package_product(
            root,
            runtimes,
            environment=environment,
            verify_headers=packaging.get("verify_headers", False),
        )
    elif native.root.resolve(strict=True) != root:
        raise ValueError("The accepted native product must belong to the SDK checkout")
    return pack_native(
        native,
        project=project,
        package_files=native_package_files(
            root, notice_prefix=packaging.get("notice_prefix", "licenses")
        ),
        nuget_config=root / "bindings/dotnet/NuGet.Config",
        runtimes=runtimes,
        sources=sources,
        input_files=inputs,
        environment=environment,
        _expected_inputs=selected_inputs,
        _expected_package_id=package,
    )


def pack_native(
    native,
    *,
    project,
    package_files,
    nuget_config,
    runtimes,
    sources=(),
    input_files=(),
    environment=None,
    windows_output_root=None,
    windows_source_inputs=None,
    _expected_inputs=None,
    _expected_package_id=None,
):
    """Pack verified native assets, optionally using a product-specific Windows receipt."""
    runtimes = sorted(set(runtimes))
    if not runtimes or set(runtimes) - set(_NATIVE_PACKAGE_RUNTIMES):
        raise ValueError("Select at least one supported native package runtime")
    root = Path(native.root).resolve()
    project, nuget_config = root / project, root / nuget_config
    input_files = tuple(Path(path).absolute() for path in input_files)
    version = native.version
    env = dotnet_tools.subprocess_environment(environment)
    dotnet = env.get("DOTNET_BIN") or shutil.which("dotnet", path=env.get("PATH"))
    if not dotnet:
        raise ValueError("Install .NET 10 or provide DOTNET_BIN.")
    package_files = {member: Path(source) for member, source in package_files.items()}
    for member in package_files:
        path = canonical_relative(member)
        if (
            path is None
            or any(char in member for char in ":\0")
            or path.parts[0] in ("lib", "runtimes")
        ):
            raise ValueError(
                "Package file must use an unreserved canonical relative path: " + member
            )
    if not {"README.md", "LICENSE"}.issubset(package_files):
        raise ValueError("Select the package README.md and LICENSE explicitly.")

    def managed_sources():
        return _managed_sources(root, project, input_files, package_files, nuget_config)

    output = root / ".native-build/packages"

    def packer_inputs():
        return hashes(
            [
                Path(__file__),
                Path(artifacts.__file__),
                Path(dotnet_tools.__file__),
                Path(distribution.__file__),
            ],
            Path(__file__).parent,
        )

    with (
        build_lock(output),
        temporary_workspace(output, prefix="pack-") as stage,
    ):
        inputs, managed_inputs = native.build_sources(), managed_sources()
        if _expected_inputs is not None and _expected_inputs.items() - managed_inputs.items():
            raise ValueError("The declared packaging inputs changed before packing")
        tool_inputs = packer_inputs()
        libraries, receipt_paths, receipt_hashes = _verified_package_libraries(
            native, runtimes, windows_output_root, windows_source_inputs
        )
        properties = {
            "Version": version,
            "UseSharedCompilation": "false",
            "SdkNativeRuntimeAssets": str(stage / "runtimes"),
        }
        if sources:
            env, restore = dotnet_tools.isolated_restore_settings(env, stage / "restore")
            properties.update(restore)
        runtime_files, accepted_bytes, staged_digests = {}, {}, {}
        linked_files = {}
        for member, source in package_files.items():
            absolute = source.absolute()
            if source.resolve() == absolute:
                accepted_bytes[member] = managed_inputs[absolute.relative_to(root).as_posix()]
            else:
                # The managed snapshot binds links themselves. Check the bytes
                # they deliver to the package separately.
                linked_files[member] = source
        universal = stage / "universal"
        for rid, (library, filename, digest) in libraries.items():
            member = f"runtimes/{rid}/native/{filename}"
            staged = stage / member
            macos = rid.startswith("osx-")
            source = universal / filename if macos else staged
            if source not in staged_digests:
                staged_digests[source] = stage_file(library, source, expected_sha256=digest)
            elif staged_digests[source] != digest:
                raise ValueError("Native library differs from its verified receipt")
            if macos:
                _prepare_macos_library(source, staged, rid)
                digest = file_sha256(staged)
            runtime_files[member] = staged
            accepted_bytes[member] = digest
        if any(
            file_sha256(path) != digest
            for path, digest in staged_digests.items()
            if path.parent == universal
        ):
            raise ValueError("Staged universal library changed while selecting macOS slices")
        managed = dotnet_tools.build_managed(
            dotnet,
            project,
            env=env,
            cwd=root,
            nuget_config=nuget_config,
            sources=sources,
            properties=properties,
            verify_style=True,
            output_targets=tuple(_MANAGED_PACKAGE_OUTPUTS),
            output_properties=("TargetFramework", "PackageId"),
            output_items=(
                *(group + "Output" for group in _MANAGED_PACKAGE_OUTPUTS),
                "PackageReference",
            ),
        )
        package_id, managed_outputs, dependencies = _managed_package_inputs(managed, root)
        if _expected_package_id is not None and package_id != _expected_package_id:
            raise ValueError("The managed project must use the declared NuGet package ID")
        selected = linked_files | managed_outputs
        accepted_bytes.update((member, file_sha256(path)) for member, path in selected.items())
        dotnet_tools.pack_project(
            dotnet,
            project,
            output=stage,
            env=env,
            cwd=root,
            no_build=True,
            properties=properties
            | {"Deterministic": "true", "DeterministicTimestamp": "1980-01-01T00:00:00Z"},
        )
        archive = stage / f"{package_id}.{version}.nupkg"
        if list(stage.glob("*.nupkg")) != [archive]:
            raise ValueError("Packing must produce exactly one native SDK package at its version")
        package_sha256 = audit_package(
            archive,
            expected_sha256=accepted_bytes,
            expected_runtime_members=runtime_files.keys(),
            expected_dependencies=dependencies,
        )
        if any(
            file_sha256(source) != accepted_bytes[member]
            for member, source in (selected | runtime_files).items()
        ):
            raise ValueError(
                "Accepted package inputs changed while packing; no package was replaced."
            )
        native_digests = {(path, digest) for path, _, digest in libraries.values()}
        if any(file_sha256(path) != digest for path, digest in native_digests):
            raise ValueError("Native library bytes differ from its verified receipt")
        if any(
            hashlib.sha256(_native_receipt_bytes(path)).hexdigest() != digest
            for path, digest in receipt_hashes.items()
        ):
            raise ValueError("Native receipt changed while packing; no package was replaced.")
        if (
            inputs != native.build_sources()
            or managed_inputs != managed_sources()
            or tool_inputs != packer_inputs()
        ):
            raise ValueError(
                "Native, managed or packaging inputs changed while packing; no package was replaced."
            )
        destination = output / archive.name
        _publish_package(
            archive,
            output,
            {
                "package": destination.name,
                "sha256": package_sha256,
                "version": version,
                "runtimes": runtimes,
                "nativeReceipts": {
                    rid: receipt_hashes[path] for rid, path in receipt_paths.items()
                },
                "nativeSources": {rid: digest for rid, (_, _, digest) in libraries.items()},
                "managedInputs": managed_inputs,
                "packagingToolInputs": tool_inputs,
                "files": accepted_bytes,
            },
        )
        print("Verified local package: " + str(destination))
        return destination


# The pinned .NET SDK selects the versions. The toolchain restore has no SDK
# package references and takes only these target packs and the host compiler.
_NATIVE_AOT_PACKS = (
    "Microsoft.AspNetCore.App.Runtime.win-x64",
    "Microsoft.DotNet.ILCompiler",
    "Microsoft.NET.ILLink.Tasks",
    "Microsoft.NETCore.App.Host.win-x64",
    "Microsoft.NETCore.App.Runtime.NativeAOT.win-x64",
    "Microsoft.NETCore.App.Runtime.win-x64",
    "Microsoft.WindowsDesktop.App.Runtime.win-x64",
    "runtime.win-x64.Microsoft.DotNet.ILCompiler",
)


def _global_json(directory):
    return next(
        (
            path
            for parent in (directory, *directory.parents)
            if (path := parent / "global.json").is_file()
        ),
        None,
    )


def _preserve_consumer_sdk(dotnet, sdk_root, work, env, runner):
    if _global_json(sdk_root) == _global_json(work):
        return

    # Evaluate with the original SDK selection, including relative global.json paths.
    project = work / "SdkSelection.proj"
    project.write_text("<Project />\n", encoding="utf-8")
    sdk = Path(
        dotnet_tools.run_command(
            [
                dotnet,
                "msbuild",
                project,
                "-nologo",
                "-noAutoResponse",
                "-getProperty:MSBuildToolsPath",
            ],
            cwd=sdk_root,
            env=env,
            runner=runner,
            stdout=subprocess.PIPE,
            text=True,
        ).stdout.strip()
    )
    if not sdk.is_absolute() or sdk.parent.name.casefold() != "sdk":
        raise ValueError("MSBuild did not report the selected .NET SDK directory")
    settings = {"version": sdk.name, "rollForward": "disable", "paths": [str(sdk.parent.parent)]}
    (work / "global.json").write_text(json.dumps({"sdk": settings}), encoding="utf-8")


def _arm64_aot_sdk(dotnet, work, env, runner, *, sdk_root=None):
    settings = {key.upper(): value for key, value in env.items()}
    install = Path(settings.get("PROGRAMW6432") or settings.get("PROGRAMFILES") or "") / "dotnet"
    executable = Path(settings.get("DOTNET_ROOT_ARM64") or install) / "dotnet.exe"
    if not executable.is_absolute() or not executable.is_file():
        raise ValueError("Install the pinned ARM64 .NET SDK or set DOTNET_ROOT_ARM64")
    executable = executable.resolve(strict=True)
    windows.require_pe_machine(executable, "arm64")

    # The scratch directory can be outside the SDK checkout that pins .NET.
    version = dotnet_tools.run_command(
        [dotnet, "--version"],
        cwd=sdk_root or Path.cwd(),
        env=env,
        runner=runner,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (work / "global.json").write_text(
        json.dumps({"sdk": {"version": version, "rollForward": "disable"}}), encoding="utf-8"
    )
    build_env = {
        key: value
        for key, value in env.items()
        if key.upper() not in {"DOTNET_BIN", "DOTNET_HOST_PATH", "DOTNET_ROOT", "DOTNET_ROOT_ARM64"}
    }
    build_env.update(
        DOTNET_BIN=str(executable),
        DOTNET_HOST_PATH=str(executable),
        DOTNET_ROOT=str(executable.parent),
        DOTNET_ROOT_ARM64=str(executable.parent),
    )
    try:
        actual = dotnet_tools.run_command(
            [executable, "--version"],
            cwd=work,
            env=build_env,
            runner=runner,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except subprocess.CalledProcessError:
        actual = None
    if actual != version:
        raise ValueError(f"Install ARM64 .NET SDK {version} at {executable.parent}")
    return executable, build_env


def _write_restore_config(directory, *, name, source, packages=()):
    config = ET.Element("configuration")
    sources = ET.SubElement(config, "packageSources")
    ET.SubElement(sources, "clear")
    ET.SubElement(sources, "add", key=name, value=str(source))
    ET.SubElement(ET.SubElement(config, "fallbackPackageFolders"), "clear")
    if packages:
        mapping = ET.SubElement(
            ET.SubElement(config, "packageSourceMapping"), "packageSource", key=name
        )
        for package in packages:
            ET.SubElement(mapping, "package", pattern=package)
    path = directory / "NuGet.Config"
    ET.ElementTree(config).write(path, encoding="utf-8", xml_declaration=True)
    return path


def _restore_native_aot_packs(dotnet, work, project, env, runner, *, arm64_host):
    packs = _NATIVE_AOT_PACKS
    if arm64_host:
        packs += ("runtime.win-arm64.Microsoft.DotNet.ILCompiler",)
    toolchain = work / "toolchain"
    toolchain.mkdir()
    compiler_project = toolchain / "Toolchain.csproj"
    # Copy only the generated properties, never the consumer's SDK references.
    settings = ET.Element("Project", Sdk="Microsoft.NET.Sdk")
    settings.append(project.find("PropertyGroup"))
    ET.ElementTree(settings).write(compiler_project, encoding="utf-8", xml_declaration=True)
    config_path = _write_restore_config(
        toolchain, name="nuget.org", source="https://api.nuget.org/v3/index.json", packages=packs
    )
    cache = toolchain / "packages"
    dotnet_tools.run_command(
        [
            *dotnet_tools.restore_arguments(dotnet, compiler_project, nuget_config=config_path),
            "--no-http-cache",
        ],
        cwd=toolchain,
        env=dict(env, NUGET_PACKAGES=str(cache)),
        runner=runner,
    )
    archives = sorted(cache.glob("*/*/*.nupkg"))
    names = {name.lower() for name in packs}
    if not archives or any(
        archive.resolve() != archive or archive.parent.parent.name.lower() not in names
        for archive in archives
    ):
        raise ValueError("Native AOT toolchain restored unexpected packages")
    return archives


def _verify_published_native(publish, sdk_packages):
    libraries = {}
    for package in sdk_packages:
        with zipfile.ZipFile(package) as archive:
            for item in archive.namelist():
                if not item.startswith("runtimes/win-x64/native/") or not item.endswith(".dll"):
                    continue
                name = PurePosixPath(item).name
                if item != "runtimes/win-x64/native/" + name or name.casefold() in libraries:
                    raise ValueError("Unexpected Windows native library member: " + item)
                with archive.open(item) as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                libraries[name.casefold()] = (name, digest)
    if not libraries or any(
        not (publish / name).is_file() or file_sha256(publish / name) != digest
        for name, digest in libraries.values()
    ):
        raise ValueError("Published native DLLs differ from the supplied SDK packages")


def _verify_restored_packages(work, feed, cache, checksums, required):
    assets = json.loads((work / "obj/project.assets.json").read_text(encoding="utf-8"))
    restore = assets["project"]["restore"]
    if {Path(source).resolve() for source in restore["sources"]} != {feed}:
        raise ValueError("Consumer restore used sources outside its local feed")
    if Path(restore["packagesPath"]).resolve() != cache or {
        Path(folder).resolve() for folder in assets["packageFolders"]
    } != {cache}:
        raise ValueError("Consumer restore used packages outside its fresh cache")
    libraries = assets["libraries"]
    if not libraries:
        raise ValueError("Consumer restore did not resolve any SDK packages")
    installed = {}
    for archive in cache.glob("*/*/*.nupkg"):
        checksum = (
            file_sha256(archive) if archive.resolve() == archive and archive.is_file() else None
        )
        if checksum not in checksums:
            name = archive.relative_to(cache).as_posix()
            raise ValueError("Restored package differs from the supplied local packages: " + name)
        installed[archive] = checksum
    resolved = set()
    for library in libraries.values():
        if library["type"] != "package":
            raise ValueError("Consumer restore resolved a source project instead of a package")
        name = library["path"]
        relative = canonical_relative(name)
        if relative is None or len(relative.parts) != 2 or ":" in name:
            raise ValueError("Consumer restore recorded an invalid cache path")
        package, version = relative.parts
        archive = cache / package / version / f"{package}.{version}.nupkg"
        if archive not in installed:
            raise ValueError("Consumer restore did not retain its package archive: " + name)
        resolved.add(installed[archive])
    missing = [package.name for package, checksum in required.items() if checksum not in resolved]
    if missing:
        raise ValueError(
            "Consumer restore did not resolve required packages: " + ", ".join(missing)
        )


def run_isolated_consumer(
    dotnet,
    *,
    packages,
    references,
    source,
    work_parent,
    env,
    sdk_root=None,
    require_all_packages=False,
    expected_package_hashes=None,
    clear_environment=(),
    exclude_paths=(),
    runtime=None,
    properties=None,
    execute=True,
    native_aot=False,
    runner=None,
):
    """Restore SDK-owned C# from only supplied local packages and a fresh cache.

    Native lookup overrides are caller-selected. Inherited .NET runtime overrides
    and dynamic-library search variables are removed for independent consumers.
    Package fixtures and runtime/portable policy stay local.
    With execute=False only restore/build run; that is not native acceptance.
    Native AOT publishes and runs a Windows x64 executable after the same local
    SDK package checks. The .NET packs are restored separately from NuGet.org.
    With require_all_packages, every supplied SDK package must be resolved.
    expected_package_hashes binds the supplied package paths to accepted bytes.
    sdk_root selects the .NET SDK from that directory when staging elsewhere.
    """
    packages = [Path(package).resolve(strict=True) for package in packages]
    if len({package.name.casefold() for package in packages}) != len(packages):
        raise ValueError("Duplicate local-feed package filename")
    if not packages or not references:
        raise ValueError("Provide local packages and explicit package references")
    accepted = expected_package_hashes or {}
    if expected_package_hashes is not None and (
        set(accepted) != set(packages)
        or any(not isinstance(digest, str) for digest in accepted.values())
    ):
        raise ValueError("Expected hashes for exactly the selected package paths")
    if dotnet_tools.RESTORE_OVERRIDES.intersection(key.casefold() for key in (properties or {})):
        raise ValueError("Consumer project properties must use the isolated restore settings")
    if native_aot and (not execute or runtime != "win-x64"):
        raise ValueError("Native AOT acceptance requires execution of a win-x64 consumer")
    work_parent = Path(work_parent).resolve()
    if sdk_root is not None:
        sdk_root = Path(sdk_root).resolve(strict=True)
    work_parent.mkdir(parents=True, exist_ok=True)
    with temporary_workspace(work_parent, prefix="consumer-") as work:
        feed = work / "feed"
        cache = work / "packages"
        feed.mkdir()
        package_hashes = {
            package: stage_file(package, feed / package.name, expected_sha256=accepted.get(package))
            for package in packages
        }
        required = package_hashes.copy() if require_all_packages else {}
        config_path = _write_restore_config(work, name="owned-local", source=feed)
        # MSBuild and NuGet search parent directories independently of NuGet.Config.
        # Stop at the fixture so checkout-local build policy cannot affect acceptance.
        for name in (
            "Directory.Build.props",
            "Directory.Build.targets",
            "Directory.Packages.props",
        ):
            (work / name).write_text("<Project />\n", encoding="utf-8")
        (work / "Directory.Build.rsp").touch()
        project = ET.Element("Project", Sdk="Microsoft.NET.Sdk")
        values = {
            "TargetFramework": "net10.0",
            "OutputType": "Exe",
            "UseAppHost": "false",
            "SelfContained": "false",
            "ImplicitUsings": "enable",
            **dotnet_tools.DISABLE_IMPLICIT_RESTORE,
            **(properties or {}),
        }
        if runtime is not None:
            values["RuntimeIdentifier"] = runtime
        if native_aot:
            values.update(PublishAot="true", SelfContained="true", UseAppHost="true")
        group = ET.SubElement(project, "PropertyGroup")
        for key, value in values.items():
            ET.SubElement(group, key).text = str(value)
        references_group = ET.SubElement(project, "ItemGroup")
        for name, version in references.items():
            ET.SubElement(references_group, "PackageReference", Include=name, Version=version)
        project_path = work / "Consumer.csproj"
        ET.ElementTree(project).write(project_path, encoding="utf-8", xml_declaration=True)
        (work / "Program.cs").write_text(source, encoding="utf-8")
        removed = {
            key.casefold()
            for key in (
                *clear_environment,
                "DOTNET_ADDITIONAL_DEPS",
                "DOTNET_RUNTIME_ID",
                "DOTNET_SERVICING",
                "DOTNET_SHARED_STORE",
                "DOTNET_STARTUP_HOOKS",
                "LD_LIBRARY_PATH",
                "DYLD_LIBRARY_PATH",
                "DYLD_FALLBACK_LIBRARY_PATH",
            )
        } | dotnet_tools.RESTORE_OVERRIDES
        clean = {key: value for key, value in env.items() if key.casefold() not in removed}
        clean["NUGET_PACKAGES"] = str(cache)
        roots = [Path(path).resolve() for path in exclude_paths]
        for key in list(clean):
            if key.casefold() == "path":
                clean[key] = os.pathsep.join(
                    part
                    for part in clean[key].split(os.pathsep)
                    if not any(Path(part).resolve().is_relative_to(root) for root in roots)
                )
        build_dotnet, build_env = dotnet, clean
        arm64_host = (
            native_aot and sys.platform == "win32" and windows.host_architecture() == "arm64"
        )
        if arm64_host:
            build_dotnet, build_env = _arm64_aot_sdk(dotnet, work, clean, runner, sdk_root=sdk_root)
        elif sdk_root is not None:
            _preserve_consumer_sdk(dotnet, sdk_root, work, clean, runner)
        if native_aot:
            for pack in _restore_native_aot_packs(
                build_dotnet, work, project, build_env, runner, arm64_host=arm64_host
            ):
                destination = feed / pack.name
                if destination.exists():
                    raise ValueError("Native AOT toolchain package conflicts with the SDK feed")
                package_hashes[pack] = stage_file(pack, destination)
        dotnet_tools.run_command(
            dotnet_tools.restore_arguments(build_dotnet, project_path, nuget_config=config_path),
            cwd=work,
            env=build_env,
            runner=runner,
        )
        _verify_restored_packages(work, feed, cache, set(package_hashes.values()), required)
        if native_aot:
            publish = work / "publish"
            dotnet_tools.run_command(
                [
                    build_dotnet,
                    "publish",
                    project_path,
                    "--no-restore",
                    "-c",
                    "Release",
                    "-o",
                    dotnet_tools.msbuild_value(publish),
                ],
                cwd=work,
                env=build_env,
                runner=runner,
            )
            executable = publish / "Consumer.exe"
            windows.require_pe_machine(executable, "x64")
            _verify_published_native(publish, packages)
            result = dotnet_tools.run_command([executable], cwd=publish, env=clean, runner=runner)
        elif execute:
            result = dotnet_tools.run_managed(
                dotnet, project_path, env=clean, cwd=work, no_restore=True, runner=runner
            )
        else:
            result = dotnet_tools.run_command(
                [dotnet, "build", project_path, "--no-restore", "--configuration", "Release"],
                cwd=work,
                env=clean,
                runner=runner,
            )
        for package, checksum in package_hashes.items():
            if file_sha256(package) != checksum or file_sha256(feed / package.name) != checksum:
                raise ValueError("Package changed during consumer validation: " + package.name)
        return result
