"""Build and verify independent macOS XCFrameworks for Rust C ABIs."""

import hashlib
import json
import os
import plistlib
import re
import sys
import tempfile
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

from . import cargo_tools, macos_framework, rust_tools
from .artifacts import (
    build_lock,
    canonical_relative,
    file_sha256,
    files,
    hashes,
    publish,
    publish_framework,
    write_json,
)
from .cargo import build_script_targets
from .cargo_build import compile_darwin_slices, verify_units
from .ffi import (
    CARGO_BUILD_RECEIPT,
    DARWIN_TARGETS,
    FfiProduct,
    cargo_build_receipt,
    tool_input_hashes,
)
from .manifest import (
    DEFAULT_FFI,
    DEFAULT_RECEIPT,
    MANIFEST,
    macos_module,
    product_options,
    receipt_filename,
    sdk_relative_path,
)
from .native_plan import select_product
from .registry_sources import RegistryArchiveIndex, RegistryInputs

MACHO_INSPECTOR = Path("crates/macos-inspector/src/lib.rs")


@contextmanager
def framework_inspector(*, cwd=None, env=None):
    """Open the shared inspector for build inputs and staged frameworks."""
    root = cargo_tools.source_root()
    with rust_tools.macho_inspector(
        root / MACHO_INSPECTOR, root / rust_tools.C_HEADER_SOURCE, cwd=cwd, env=env
    ) as inspector:
        yield inspector


@contextmanager
def framework_receipt_sessions():
    """Share receipt helpers with identical compiler inputs for one operation."""
    with ExitStack() as stack:
        tools = {}

        def open_receipt(*, cwd, env, expected_sha256):
            key = (cwd, frozenset(env.items()), expected_sha256)
            if key not in tools:
                tools[key] = stack.enter_context(
                    cargo_build_receipt(cwd=cwd, env=env, expected_sha256=expected_sha256)
                )
            return nullcontext(tools[key])

        yield open_receipt


def abi_probe_architecture():
    architecture = os.uname().machine
    if architecture not in macos_framework.ARCHITECTURES:
        raise ValueError("The macOS ABI probe requires an arm64 or x86_64 process")
    return architecture


def _framework_placement(bundle, *, allow_bundle_rename=False):
    return macos_framework.FrameworkSnapshot(bundle).placement(
        allow_bundle_rename=allow_bundle_rename
    )


class XcframeworkBuilder(FfiProduct):
    def __init__(
        self,
        root,
        ffi=DEFAULT_FFI,
        *,
        symbol_prefix,
        minimum_macos,
        receipt=DEFAULT_RECEIPT,
        target_directory="target/native",
        notice_packages=None,
        notice_directory="ThirdParty",
        specification=MANIFEST,
    ):
        super().__init__(
            root,
            ffi,
            symbol_prefix=symbol_prefix,
            notice_packages=notice_packages,
            notice_directory=notice_directory,
            specification=specification,
        )
        if self.generated_bindings:
            self.module = self.generated_bindings.module
        else:
            module_map = re.search(r"\bmodule\s+(\w+)", self.module_map.read_text())
            if module_map is None:
                raise ValueError("The XCFramework module map must declare its module name")
            self.module = module_map[1]
            if self.module != macos_module(self.ffi, self.binding_settings):
                raise ValueError("The XCFramework module map differs from Cargo metadata")
        settings = self.manifest["package"].get("metadata", {}).get("xcframework", {})
        if not isinstance(settings, dict) or settings.keys() != {"bundle-identifier"}:
            raise ValueError("Declare bundle-identifier under Cargo package.metadata.xcframework")
        self.bundle_identifier = settings["bundle-identifier"]
        if not isinstance(self.bundle_identifier, str) or not re.fullmatch(
            r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*", self.bundle_identifier
        ):
            raise ValueError(
                "The XCFramework bundle identifier must use letters, digits, dots or hyphens"
            )
        if not isinstance(minimum_macos, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", minimum_macos):
            raise ValueError("The minimum macOS version must have major.minor form")
        self.minimum_macos = minimum_macos
        self.artifact = self.root / "Artifacts" / (self.module + ".xcframework")
        self.receipt = self.root / "Artifacts" / receipt_filename(receipt)
        self.targets = DARWIN_TARGETS
        if not isinstance(target_directory, str):
            raise ValueError("Native target_directory must be a nonempty string")
        self.target_directory = self.root / sdk_relative_path(
            self.root, target_directory, "target_directory"
        )

    @property
    def configuration(self):
        return dict(
            package=self.package,
            library=self.library,
            module=self.module,
            bundleIdentifier=self.bundle_identifier,
            ffi=self.ffi.relative_to(self.root).as_posix(),
            symbolPrefix=self.symbol_prefix,
            minimumMacOS=self.minimum_macos,
            targets=list(self.targets),
            noticePackages=list(self.notice_packages),
            noticeDirectory=self.notice_root.relative_to(self.root).as_posix(),
            specification=self.specification.relative_to(self.root).as_posix(),
        )

    def tool_inputs(self):
        root = cargo_tools.source_root(package=Path(__file__).parent)
        return tool_input_hashes(
            Path(__file__), Path(rust_tools.__file__), Path(macos_framework.__file__)
        ) | hashes([root / MACHO_INSPECTOR, root / rust_tools.C_HEADER_SOURCE], root)

    def _production_sources(self, inspector, *, expected_sha256, expected_header_sha256):
        deps = [
            self.target_directory / target / "release" / ("lib" + self.library + ".d")
            for target in self.targets
        ]
        return inspector.production_sources(
            deps,
            root=self.root,
            target_directory=self.target_directory,
            required=self.ffi.relative_to(self.root) / "src/lib.rs",
            expected_sha256=expected_sha256,
            expected_header_sha256=expected_header_sha256,
        )

    def _input_roots(self, roots):
        if not isinstance(roots, list):
            raise ValueError("Build-script input roots must be a list")
        selected = set()
        outputs = [
            (self.root / name).resolve()
            for name in (".git", "Artifacts", "target", ".native-build")
        ] + [self.target_directory.resolve()]

        def identities(path):
            result = []
            for ancestor in (path, *path.parents):
                try:
                    info = ancestor.stat()
                except FileNotFoundError:
                    result.append(None)
                else:
                    result.append((info.st_dev, info.st_ino))
            return result

        for name in roots:
            if not isinstance(name, str):
                raise ValueError("Build-script input roots must be relative directories")
            relative = canonical_relative(name)
            if relative is None or ":" in name:
                raise ValueError("Build-script input root must be a canonical relative directory")
            path = self.root
            for part in relative.parts:
                path /= part
                if path.is_symlink():
                    raise ValueError("Build-script input root contains a symlink")
            if not path.is_dir():
                raise ValueError("Build-script input root must be an existing directory")
            source_ids = identities(path)
            if source_ids[0] is None:
                raise ValueError("Build-script input root changed during validation")
            for output in outputs:
                # resolve() can retain case aliases. Existing ancestor identities
                # also cover output directories that have not been created yet.
                output_ids = identities(output)
                if (
                    path.is_relative_to(output)
                    or output.is_relative_to(path)
                    or source_ids[0] in output_ids
                    or output_ids[0] is not None
                    and output_ids[0] in source_ids
                ):
                    raise ValueError(
                        "Build-script input root overlaps repository metadata or output"
                    )
            selected.add(path)
        return sorted(selected)

    def _build_script_roots(self, packages):
        roots = []
        for package in packages:
            scripts = build_script_targets(package)
            if not scripts:
                continue
            root = Path(package["manifest_path"]).parent
            if not root.is_absolute() or not root.is_relative_to(self.root):
                raise ValueError("Local build-script package escapes the repository")
            relative = root.relative_to(self.root).as_posix()
            self._input_roots([relative])
            for script in scripts:
                if (
                    not script.is_absolute()
                    or not script.is_relative_to(root)
                    or ".." in script.relative_to(root).parts
                ):
                    raise ValueError("Local build script must stay inside its package input root")
                path = root
                for part in script.relative_to(root).parts:
                    path /= part
                    if path.is_symlink():
                        raise ValueError("Local build script contains a symlink")
                if not script.is_file():
                    raise ValueError("Local build script must be an existing ordinary file")
            roots.append(relative)
        return sorted(set(roots))

    def _build_script_inventory(self, roots):
        selected, directories = set(), set()

        def failed(error):
            raise ValueError("Cannot enumerate build-script input tree") from error

        for root in self._input_roots(roots):
            for directory, names, filenames in os.walk(root, followlinks=False, onerror=failed):
                base = Path(directory)
                if base.is_symlink() or not base.is_dir():
                    raise ValueError("Build-script input directory changed while enumerating")
                directories.add(base.relative_to(self.root).as_posix())
                for name in names + filenames:
                    path = base / name
                    if path.is_symlink():
                        raise ValueError("Build-script input tree contains a symlink")
                    if name in names:
                        if not path.is_dir():
                            raise ValueError(
                                "Build-script input tree contains an invalid directory"
                            )
                    elif not path.is_file():
                        raise ValueError("Build-script input tree contains a non-regular file")
                    elif name != ".DS_Store":
                        selected.add(path)
        return sorted(selected), sorted(directories)

    def _input_snapshot(self, production_sources=None, *, build_script_roots=None, receipt=None):
        if production_sources is None:
            if receipt is None:
                receipt = json.loads(self.receipt.read_text())
            if "buildScriptInputRoots" not in receipt or not isinstance(
                receipt.get("buildScriptInputDirectories"), list
            ):
                raise ValueError(
                    "Native receipt lacks build-script inventory; rebuild the artifact"
                )
            production_sources = [self.root / name for name in receipt["productionSources"]]
            build_script_roots = receipt["buildScriptInputRoots"]
        elif build_script_roots is None:
            raise ValueError("Explicit production sources require build-script input roots")
        for path in production_sources:
            if not path.resolve().is_relative_to(self.root):
                raise ValueError("Production source escapes the SDK")
        script_files, directories = self._build_script_inventory(build_script_roots)
        return (
            self._source_hashes(
                self._mandatory_sources() + list(production_sources) + script_files
            ),
            directories,
        )

    def inputs(self, production_sources=None, *, build_script_roots=None):
        return self._input_snapshot(production_sources, build_script_roots=build_script_roots)[0]

    @property
    def _abi_getter(self):
        return self.symbol_prefix + "abi_version"

    @property
    def _install_name(self):
        return macos_framework.framework_install_name(self.module)

    @property
    def framework_member(self):
        return Path("macos-arm64_x86_64") / (self.module + ".framework")

    def verify(self, env=None, *, inspector=None, receipt_session=None):
        receipt = self.receipt.read_bytes()
        self._verify_receipt(
            json.loads(receipt),
            env=env,
            inspector=inspector,
            receipt_session=receipt_session,
        )
        return hashlib.sha256(receipt).hexdigest()

    def _verify_receipt(
        self,
        receipt,
        *,
        env=None,
        placement=None,
        inspector=None,
        receipt_tool=None,
        receipt_session=None,
        capture_outputs=None,
        copied_framework=None,
        verified_abi=None,
    ):
        env = env or os.environ.copy()
        if macos_framework.framework_receipt_configuration(receipt) != self.configuration:
            raise ValueError("Native build contract changed; rebuild with the pinned tooling")
        tool_inputs = self.tool_inputs()
        if receipt.get("toolInputs") != tool_inputs or (
            receipt["inputs"],
            receipt.get("buildScriptInputDirectories"),
        ) != self._input_snapshot(receipt=receipt):
            raise ValueError(
                "Production source, build tooling or notices changed; rebuild the native artifact"
            )
        if not receipt["compiler"].startswith("rustc " + self.compiler + " "):
            raise ValueError("Native compiler differs from rust-toolchain.toml")
        with self._cargo_receipt_session(
            receipt_tool, env, tool_inputs, receipt_session
        ) as verifier:
            verify_units(
                receipt.get("cargoBuild"),
                receipt.get("dependencies"),
                self.targets,
                self.package,
                self.library,
                receipt_tool=verifier,
            )
        # Match every output to the receipt before the native ABI probe loads it.
        outputs = (
            macos_framework.framework_inventory(self.artifact, relative_to=self.root)
            if capture_outputs is None
            else capture_outputs()
        )
        if receipt.get("outputs") != outputs:
            raise ValueError("Native artifact differs from its receipt")
        bindings = self.generated_bindings
        if bindings is not None:
            # The input snapshot already matched the generated source-side files.
            contents = self.artifact / self.framework_member / "Versions/A"
            for source, member in (
                (bindings.header, contents / "Headers" / bindings.header.name),
                (bindings.module_map, contents / "Modules/module.modulemap"),
            ):
                source_path = source.relative_to(self.root).as_posix()
                member_path = member.relative_to(self.root).as_posix()
                if outputs.get(member_path) != receipt["inputs"][source_path]:
                    raise ValueError(f"Generated C headers or module maps differ: {member_path}")
        abi_version = receipt.get("abiVersion")
        if type(abi_version) is not int or receipt.get("abiProbeArchitecture") not in {
            "arm64",
            "x86_64",
        }:
            raise ValueError("Native ABI receipt differs from the public headers")
        framework = (self.artifact / self.framework_member).resolve(strict=True)
        self._verify_framework(
            framework if copied_framework is None else copied_framework,
            receipt,
            recorded_at=framework.relative_to(self.root),
            env=env,
            inspector=inspector,
            expected_abi=abi_version,
            verified_abi=verified_abi,
        )
        if placement is not None and (
            _framework_placement(self.artifact, allow_bundle_rename=True) != placement
        ):
            raise ValueError("Installed framework file identity changed")
        print(
            "Native artifact matches production sources, toolchain, ABI and retained notices: "
            + self.module
        )

    def _verify_framework(
        self,
        framework,
        receipt,
        *,
        recorded_at,
        env,
        inspector=None,
        expected_abi=None,
        verified_abi=None,
    ):
        if verified_abi is not None and verified_abi != expected_abi:
            raise ValueError("Native ABI receipt differs from the public headers")
        info = plistlib.loads((framework / "Resources/Info.plist").read_bytes())
        if info.get("MinimumOSVersion") != self.minimum_macos:
            raise ValueError("Framework metadata differs from the SDK minimum OS")
        if info.get("CFBundleIdentifier") != self.bundle_identifier:
            raise ValueError("Framework metadata differs from the SDK bundle identifier")
        if verified_abi is not None:
            # Publication rechecks the bytes of the framework already probed in staging.
            return None
        library = framework / self.module
        binary = library.resolve(strict=True)
        if not binary.is_relative_to(framework):
            raise ValueError("Native framework library escapes its bundle")
        digest = receipt["outputs"].get((recorded_at / binary.relative_to(framework)).as_posix())
        if digest is None:
            raise ValueError("Native framework library is missing from its receipt")
        with self._inspection_session(inspector, env) as inspect:
            symbols, version = inspect.inspect_c_header(
                binary,
                expected_sha256=receipt["toolInputs"][MACHO_INSPECTOR.as_posix()],
                expected_header_sha256=receipt["toolInputs"][rust_tools.C_HEADER_SOURCE.as_posix()],
                minimum_macos=self.minimum_macos,
                install_name=self._install_name,
                header=b"\n".join(path.read_bytes() for path in self.headers),
                symbol_prefix=self.symbol_prefix,
                abi_macro=self._abi_getter.upper(),
            )
        if expected_abi is not None and version != expected_abi:
            raise ValueError("Native ABI receipt differs from the public headers")
        macos_framework.verify_signature(framework, env=env)
        self.probe_abi(library, env, expected_sha256=digest, abi_version=version)
        return symbols, version

    def probe_abi(self, library, env, *, expected_sha256=None, abi_version):
        architecture = abi_probe_architecture()
        framework_directory = library.parent.parent
        probe_env = {name: value for name, value in env.items() if not name.startswith("DYLD_")}
        if expected_sha256 is None:
            expected_sha256 = file_sha256(library)
        with tempfile.TemporaryDirectory(prefix="sdk-abi-") as temporary:
            probe = self.compile_abi_probe(
                Path(temporary) / "probe",
                compiler=["xcrun", "clang"],
                libraries=[library],
                env=probe_env,
                abi_versions={self._abi_getter: abi_version},
                flags=[
                    "-arch",
                    architecture,
                    "-mmacosx-version-min=" + self.minimum_macos,
                    "-Xlinker",
                    "-rpath",
                    "-Xlinker",
                    str(framework_directory),
                ],
            )
            self.run_abi_probe(probe, probe_env)
        if file_sha256(library) != expected_sha256:
            raise ValueError("Native framework changed during the ABI probe")

    def build(self, env=None, *, inspector=None, archive_index=None, receipt_session=None):
        if sys.platform != "darwin":
            raise ValueError("XCFramework generation requires native macOS tools")
        environment = dict(env or os.environ, MACOSX_DEPLOYMENT_TARGET=self.minimum_macos)
        rust_tools.select_build_rustc(self.root, environment)
        if archive_index is None:
            archive_index = RegistryArchiveIndex()
        with (
            build_lock(self.root / ".native-build"),
            self._inspection_session(inspector, environment) as session,
        ):
            tool_inputs = self.tool_inputs()
            with self._cargo_receipt_session(
                None, environment, tool_inputs, receipt_session
            ) as receipt_tool:
                return self._build(
                    environment,
                    inspector=session,
                    archive_index=archive_index,
                    receipt_tool=receipt_tool,
                    tool_inputs=tool_inputs,
                )

    def _cargo_receipt_session(self, receipt_tool, env, tool_inputs, receipt_session):
        if receipt_tool is not None:
            return nullcontext(receipt_tool)
        open_receipt = cargo_build_receipt if receipt_session is None else receipt_session
        return open_receipt(
            cwd=self.root, env=env, expected_sha256=tool_inputs[CARGO_BUILD_RECEIPT.as_posix()]
        )

    def _inspection_session(self, inspector, env):
        if inspector is None:
            return framework_inspector(cwd=self.root, env=env)
        return nullcontext(inspector)

    def _installed_product(self):
        destination = self.artifact.parent
        if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
            raise ValueError("Artifact destination must be an ordinary directory")
        if self.artifact.is_symlink() or (self.artifact.exists() and not self.artifact.is_dir()):
            raise ValueError("Replaced XCFramework must be an ordinary directory")
        if self.receipt.is_symlink() or (self.receipt.exists() and not self.receipt.is_file()):
            raise ValueError("Replaced XCFramework receipt must be an ordinary file")
        paths = files(self.artifact)
        if self.receipt.is_file():
            paths.append(self.receipt)
        return self.artifact.is_dir(), hashes(paths, self.root)

    def _build(self, env, *, inspector, archive_index, receipt_tool, tool_inputs):
        runtime_files, compiler = self.capture_runtime_notices(env)
        compiler_report = compiler.report.strip()
        if not compiler_report.startswith("rustc " + self.compiler + " "):
            raise ValueError("Preinstall the SDK's pinned Rust compiler and Darwin targets")
        before = self.build_sources(windows=False)
        graph, notice_graph = self.prepare_dependencies(
            env, targets=self.targets, archive_index=archive_index
        )
        registry_inputs = RegistryInputs(archive_index)
        notice_files = self.capture_notices(
            notice_graph, runtime_files, registry_inputs=registry_inputs
        )
        dependencies = graph.configure_remaps(
            env, sysroot=compiler.sysroot, registry_inputs=registry_inputs
        )
        script_roots = self._build_script_roots(graph.workspace_packages)
        before_directories = self._build_script_inventory(script_roots)[1]
        previous_outputs = self._installed_product()
        libraries, cargo_build = compile_darwin_slices(
            root=self.root,
            package=self.package,
            packages_by_target={
                target: graph.packages_for_target(target) for target in self.targets
            },
            library=self.library,
            install_name=self._install_name,
            minimum_macos=self.minimum_macos,
            target_directory=self.target_directory,
            env=env,
            receipt_tool=receipt_tool,
        )
        production = self._production_sources(
            inspector,
            expected_sha256=tool_inputs[MACHO_INSPECTOR.as_posix()],
            expected_header_sha256=tool_inputs[rust_tools.C_HEADER_SOURCE.as_posix()],
        )
        source_inputs, script_directories = self._input_snapshot(
            production, build_script_roots=script_roots
        )
        if script_directories != before_directories:
            raise ValueError("Build-script input directories changed during build")
        if self.tool_inputs() != tool_inputs:
            raise ValueError("Native build tooling changed during build")
        directory = self.root / ".native-build"
        directory.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory) as temporary:
            work = Path(temporary)
            stage = work / "Artifacts"
            destination = self.root / "Artifacts"
            output = stage / self.artifact.name
            stage.mkdir()
            macos_framework.create_xcframework(
                output,
                work,
                module=self.module,
                bundle_identifier=self.bundle_identifier,
                version=self.version,
                minimum_macos=self.minimum_macos,
                libraries=libraries,
                headers={
                    header.relative_to(self.ffi / "include").as_posix(): header.read_bytes()
                    for header in self.headers
                },
                module_map=self._read_module_map(),
                notices=self.notices(notice_files),
                env=env,
            )
            record = dict(
                schema=macos_framework.FRAMEWORK_RECEIPT_SCHEMA,
                configuration=self.configuration,
                compiler=compiler_report,
                deploymentTarget=self.minimum_macos,
                linkage="dynamic-framework",
                architectures=["arm64", "x86_64"],
                abiProbeArchitecture=abi_probe_architecture(),
                dependencies=dependencies,
                cargoBuild=cargo_build,
                toolInputs=tool_inputs,
                productionSources=[p.relative_to(self.root).as_posix() for p in production],
                buildScriptInputRoots=script_roots,
                buildScriptInputDirectories=script_directories,
                inputs=source_inputs,
                outputs=macos_framework.framework_inventory(output, relative_to=work),
            )
            framework = output / self.framework_member
            symbols, version = self._verify_framework(
                framework,
                record,
                recorded_at=framework.relative_to(work),
                env=env,
                inspector=inspector,
            )
            record.update(exportedSymbols=symbols, abiVersion=version)
            receipt = stage / self.receipt.name
            write_json(receipt, record)
            placement = _framework_placement(output, allow_bundle_rename=True)
            if (
                self.dependency_provenance(
                    env, targets=self.targets, registry_inputs=registry_inputs
                )
                != dependencies
                or self.build_sources(windows=False) != before
                or self.tool_inputs() != tool_inputs
                or self._installed_product() != previous_outputs
                or self._input_snapshot(production, build_script_roots=script_roots)
                != (source_inputs, script_directories)
            ):
                raise ValueError(
                    "SDK source or artifact changed during build; staged output was not installed"
                )
            final_runtime_files, final_compiler = self.capture_runtime_notices(env)
            if final_compiler != compiler:
                raise ValueError(
                    "Rust compiler changed during build; staged output was not installed"
                )
            if (
                self.capture_notices(
                    notice_graph, final_runtime_files, registry_inputs=registry_inputs
                )
                != notice_files
            ):
                raise ValueError(
                    "Third-party notices changed during build; staged output was not installed"
                )
            registry_inputs.reverify()

            receipt_digest = None

            def verify_installation():
                nonlocal receipt_digest
                if self.receipt.is_symlink():
                    raise ValueError("Installed framework receipt changed")
                data = self.receipt.read_bytes()
                installed = json.loads(data)
                if installed != record:
                    raise ValueError("Installed framework receipt changed")
                self._verify_receipt(
                    installed,
                    env=env,
                    placement=placement,
                    receipt_tool=receipt_tool,
                    verified_abi=version,
                )
                receipt_digest = hashlib.sha256(data).hexdigest()

            if destination.exists():
                publish_framework(output, receipt, destination, verify_installation)
            else:
                publish(stage, destination, verify_installation)
            return receipt_digest


def xcframeworks(root=None, *, product=None):
    root, products = product_options(root)
    if product is not None:
        products = {product: select_product(products, product)}
    if any("minimum_macos" not in options for options in products.values()):
        raise ValueError("XCFramework artifacts require a minimum macOS version")
    builders = {name: XcframeworkBuilder(root, **options) for name, options in products.items()}
    if len({product.module.casefold() for product in builders.values()}) != len(builders):
        raise ValueError("Native artifacts must have distinct module values")
    if len({product.receipt.name.casefold() for product in builders.values()}) != len(builders):
        raise ValueError("Native artifacts must have distinct receipt values")
    if len({product.bundle_identifier.casefold() for product in builders.values()}) != len(
        builders
    ):
        raise ValueError("Native artifacts must have distinct bundle identifiers")
    return builders


def xcframework(root=None, kind=None):
    return select_product(xcframeworks(root, product=kind), kind)
