"""Assemble and inspect macOS frameworks from caller-supplied build products."""

import hashlib
import json
import os
import plistlib
import re
import stat
import subprocess
import unicodedata
from pathlib import Path, PurePosixPath

ARCHITECTURES = {"arm64", "x86_64"}
FRAMEWORK_RECEIPT_SCHEMA = 3


def framework_members(bundle):
    """Yield validated paths, ZIP names, modes, and literal symlink bytes."""
    bundle = Path(bundle).absolute()
    if not bundle.is_dir() or bundle.resolve(strict=True) != bundle:
        raise ValueError(f"Expected an ordinary XCFramework directory: {bundle}")
    pending, seen = [bundle], set()
    while pending:
        path = pending.pop()
        name = path.relative_to(bundle.parent).as_posix()
        key = unicodedata.normalize("NFC", name).casefold()
        if (
            key in seen
            or path.name.endswith((".", " "))
            or any(char in path.name for char in ("\\", ":"))
            or any(ord(char) < 32 for char in path.name)
        ):
            raise ValueError(f"Invalid or aliased framework input: {name!r}")
        seen.add(key)
        mode = path.lstat().st_mode
        if mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
            raise ValueError(f"Unexpected framework permissions: {name!r}")
        link = None
        if stat.S_ISDIR(mode):
            pending.extend(sorted(path.iterdir(), reverse=True))
        elif stat.S_ISLNK(mode):
            target = os.readlink(path)
            if Path(target).is_absolute():
                raise ValueError(f"Framework link escapes its bundle: {name!r}")
            try:
                resolved = (path.parent / target).resolve(strict=True)
            except (OSError, RuntimeError) as error:
                raise ValueError(f"Cannot resolve framework link: {name!r}") from error
            if not resolved.is_relative_to(bundle):
                raise ValueError(f"Framework link escapes its bundle: {name!r}")
            link = os.fsencode(target)
        elif not stat.S_ISREG(mode):
            raise ValueError(f"Unexpected framework input: {name!r}")
        yield path, name, mode, link


def framework_link_sha256(link):
    return hashlib.sha256(b"symlink:" + link).hexdigest()


def framework_inventory(bundle, *, relative_to):
    """Hash file bytes and literal links with keys relative to the caller's receipt root."""
    relative_to = Path(relative_to).absolute()
    inventory = {}
    for path, _, mode, link in framework_members(bundle):
        name = path.relative_to(relative_to).as_posix()
        if link is not None:
            inventory[name] = framework_link_sha256(link)
        elif stat.S_ISREG(mode):
            with path.open("rb") as stream:
                inventory[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return inventory


def framework_receipt_configuration(record):
    """Return the build configuration from a current producer receipt."""
    configuration = record.get("configuration") if isinstance(record, dict) else None
    if isinstance(configuration, dict) and record.get("schema") == FRAMEWORK_RECEIPT_SCHEMA:
        return configuration
    return None


def framework_outputs_match(record, bundle, *, relative_to):
    """Compare every file and symlink in the bundle to its recorded digest."""
    return record.get("outputs") == framework_inventory(bundle, relative_to=relative_to)


def verify_framework_snapshot(receipt, bundle, *, relative_to, module, ffi, expected_inputs):
    """Verify a prepared SDK framework against its receipt and declared source inputs."""
    record = json.loads(Path(receipt).read_bytes())
    configuration = framework_receipt_configuration(record)
    if (
        configuration is None
        or configuration.get("module") != module
        or configuration.get("ffi") != ffi
        or not framework_outputs_match(record, bundle, relative_to=relative_to)
    ):
        raise ValueError("Framework bytes differ from the producer receipt")
    inputs = record.get("inputs")
    if not isinstance(inputs, dict) or any(
        inputs.get(path) != digest for path, digest in expected_inputs.items()
    ):
        raise ValueError("Framework source inputs differ from the declared build inputs")
    return record


def verify_framework_source_snapshot(record, *, root, source_paths, tracked_paths):
    """Check a receipt against the tracked source tree selected by its caller."""
    root = Path(root)
    inputs = record.get("inputs")
    production = record.get("productionSources", [])
    if (
        not isinstance(inputs, dict)
        or not isinstance(production, list)
        or not all(isinstance(name, str) for name in production)
    ):
        raise ValueError("Invalid framework source inputs in the producer receipt")
    tracked_inputs = inputs.keys() & tracked_paths
    required = {"Cargo.lock", "Cargo.toml", "rust-toolchain.toml", *source_paths, *production}
    # Generated inputs and the native manifest projection have no tracked path.
    if not required <= tracked_inputs or any(
        hashlib.sha256((root / name).read_bytes()).hexdigest() != inputs[name]
        for name in tracked_inputs
    ):
        raise ValueError("Framework source inputs differ from the tracked source tree")


def _run(*arguments, env):
    return subprocess.check_output(list(map(str, arguments)), env=env, text=True).strip()


def _macho_slices(library, *command, env, heading="architecture"):
    output = subprocess.check_output(["xcrun", *command, str(library)], env=env, text=True)
    prefix, *sections = re.split(
        rf"^{re.escape(str(library))} \({heading} (\w+)\):\n", output, flags=re.M
    )
    if prefix.strip("\n") or len(sections) != 4:
        raise ValueError("Expected one Mach-O inspection result per architecture")
    slices = dict(zip(sections[::2], sections[1::2], strict=True))
    if slices.keys() != ARCHITECTURES:
        raise ValueError("Expected one Mach-O inspection result per architecture")
    return slices


def framework_install_name(module):
    return f"@rpath/{module}.framework/Versions/A/{module}"


def verify_platform(library, *, minimum_macos, install_name, env=None):
    architectures = _run("xcrun", "lipo", "-archs", library, env=env).split()
    if len(architectures) != len(ARCHITECTURES) or set(architectures) != ARCHITECTURES:
        raise ValueError("Native framework must contain exactly arm64 and x86_64")

    for output in _macho_slices(library, "vtool", "-show-build", env=env).values():
        if re.findall(r"^\s*platform (\S+)", output, re.M) != ["MACOS"] or re.findall(
            r"^\s*minos (\S+)", output, re.M
        ) != [minimum_macos]:
            raise ValueError("Native platform/minimum OS differs from the required macOS version")
    install_names = _macho_slices(library, "otool", "-arch", "all", "-D", env=env)
    for architecture, actual in install_names.items():
        if actual != install_name + "\n":
            raise ValueError(f"Native framework install name differs on {architecture}")


def verify_symbols(library, *, expected_exports, env=None):
    expected = sorted(expected_exports)
    if not expected or len(set(expected)) != len(expected):
        raise ValueError("The framework requires distinct public exports")
    slices = _macho_slices(
        library, "nm", "-arch", "all", "-gjU", env=env, heading="for architecture"
    )
    for architecture, output in slices.items():
        actual = sorted(output.strip("\n").splitlines())
        if actual != expected:
            differences = sorted(set(actual) ^ set(expected))
            message = str(differences) if differences else "duplicate exports"
            raise ValueError(
                f"Native exports differ from the C header on {architecture}: {message}"
            )


def verify_library(library, *, minimum_macos, install_name, expected_exports, env=None):
    """Inspect both slices for the expected platform, install name and C ABI symbols."""
    verify_platform(library, minimum_macos=minimum_macos, install_name=install_name, env=env)
    verify_symbols(library, expected_exports=expected_exports, env=env)


def verify_signature(framework, *, env=None):
    subprocess.run(["codesign", "--verify", "--strict", str(framework)], env=env, check=True)


def _header_path(name):
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != name
        or ".." in path.parts
        or "\\" in name
    ):
        raise ValueError("Framework header names must be canonical relative paths")
    return path


def create_xcframework(
    output,
    work,
    *,
    module,
    bundle_identifier,
    version,
    minimum_macos,
    libraries,
    headers,
    module_map,
    notices,
    expected_exports,
    env=None,
):
    """Create a locally signed, versioned XCFramework within caller-owned staging."""
    if not re.fullmatch(r"[A-Za-z_]\w*", module, flags=re.ASCII):
        raise ValueError("A C module name is required")
    output, work = Path(output).absolute(), Path(work).absolute()
    for directory in (work, output.parent):
        if not directory.is_dir() or directory.resolve() != directory:
            raise ValueError("XCFramework staging must use ordinary directories")
    if output.exists() or output.is_symlink():
        raise ValueError("XCFramework staging must use a new output path")
    libraries = tuple(libraries)
    if len(libraries) != len(ARCHITECTURES):
        raise ValueError("Provide the two macOS framework slices")
    header_files = [(_header_path(name), data) for name, data in headers.items()]

    framework = work / (module + ".framework")
    framework.mkdir()
    contents = framework / "Versions/A"
    for component in ("Headers", "Modules", "Resources"):
        (contents / component).mkdir(parents=True)
        (framework / component).symlink_to("Versions/Current/" + component)
    (framework / "Versions/Current").symlink_to("A")
    (framework / module).symlink_to("Versions/Current/" + module)
    library = contents / module
    _run("xcrun", "lipo", "-create", *libraries, "-output", library, env=env)
    _run("xcrun", "strip", "-S", library, env=env)
    verify_library(
        library,
        minimum_macos=minimum_macos,
        install_name=framework_install_name(module),
        expected_exports=expected_exports,
        env=env,
    )
    for name, data in header_files:
        destination = contents / "Headers" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb") as stream:
            stream.write(data)
    (contents / "Modules/module.modulemap").write_bytes(module_map)
    (contents / "Resources/Info.plist").write_bytes(
        plistlib.dumps(
            dict(
                CFBundleIdentifier=bundle_identifier,
                CFBundleName=module,
                CFBundleExecutable=module,
                CFBundlePackageType="FMWK",
                CFBundleVersion=version,
                CFBundleShortVersionString=version,
                MinimumOSVersion=minimum_macos,
            )
        )
    )
    (contents / "Resources/ThirdPartyNotices.txt").write_bytes(notices)
    _run("codesign", "--force", "--sign", "-", "--timestamp=none", framework, env=env)
    _run("xcodebuild", "-create-xcframework", "-framework", framework, "-output", output, env=env)
