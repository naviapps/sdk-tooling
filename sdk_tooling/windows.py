"""Native Windows compiler environment and DLL contract verification; no VM effects."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

from . import cargo_tools, rust_tools, windows_msvc, workspaces
from .artifacts import (
    build_lock,
    copy_sha256,
    file_sha256,
    files,
    hashes,
    publish,
    stage_native,
    write_json,
)
from .cargo import CargoDependencies, _notice_environment
from .cargo_build import CargoBuildReceipt, compile_units, rustflags, verify_units
from .ffi import CARGO_BUILD_RECEIPT, cargo_build_receipt, tool_input_hashes
from .windows_msvc import MSVC_MACHINES, MSVC_TARGETS, host_architecture

PE_INSPECTOR = Path("crates/windows-pe/src/lib.rs")


class PEContract(NamedTuple):
    inspection: dict
    abi_versions: dict[str, int]


class _PublishedBuild(NamedTuple):
    path: Path
    receipt: dict
    receipt_sha256: str
    receipt_tool: CargoBuildReceipt
    contract: PEContract
    registry_env: dict


class _PEInspector:
    def __init__(self, tool, executable, target):
        self._tool = tool
        self._executable = executable
        self._target = target

    def _run(self, *args, input_bytes):
        result = self._tool.run(*args, input_bytes=input_bytes)
        if result.returncode == 2:
            raise ValueError(result.stderr.decode().strip())
        if result.returncode == 1 and result.stderr and not result.stdout:
            raise OSError(result.stderr.decode().strip())
        result.check_returncode()
        return result.stdout.decode("ascii")

    def _inspection(self, path, machine, exports, imports, allow_import):
        if imports and not imports.endswith("\0"):
            raise ValueError("Unexpected import list from the Windows PE inspector")
        imports = imports.split("\0")[:-1]
        for library in imports:
            if allow_import is not None and not allow_import(library):
                raise ValueError("Unexpected runtime dependency: " + library)
        if self._target is not None:
            print(f"Verified PE image {Path(path).name}.", flush=True)
        return {"machine": hex(machine), "exports": exports, "imports": imports}

    def __call__(self, path, machine, symbols, *, allow_import=None, require_static_crt=False):
        names = sorted(symbols)
        command, request = rust_tools.pe_inspection_request(
            self._executable, path, machine, names, require_static_crt=require_static_crt
        )
        imports = self._run(*command[1:], input_bytes=request)
        return self._inspection(path, machine, names, imports, allow_import)

    def inspect_c_header(
        self, path, machine, headers, symbol_prefix, *, allow_import=None, require_static_crt=False
    ):
        flags = ["--require-static-crt"] if require_static_crt else []
        response = self._run(
            "--inspect-c-header",
            Path(path).absolute(),
            f"{machine:x}",
            symbol_prefix,
            *flags,
            input_bytes=b"\n".join(Path(header).read_bytes() for header in headers),
        )
        portable, _, rest = response.partition("\0")
        windows, _, names = rest.partition("\0")
        exports, separator, imports = names.partition("\0\0")
        if not (
            portable.isdecimal() and (not windows or windows.isdecimal()) and exports and separator
        ):
            raise ValueError("Unexpected C header contract from the Windows PE inspector")
        versions = {symbol_prefix + "abi_version": int(portable)}
        if windows:
            versions[symbol_prefix + "windows_abi_version"] = int(windows)
        return PEContract(
            self._inspection(path, machine, exports.split("\0"), imports, allow_import),
            versions,
        )


def require_pe_machine(path, architecture):
    """Require the selected Windows machine before loading or executing a PE image."""
    if windows_msvc.executable_machine(path) != MSVC_MACHINES[architecture]:
        raise ValueError(f"Expected target-native {architecture} PE image: {path}")


def require_rust_target_stdlib(path, target):
    libdir = Path(path)
    if not libdir.is_absolute() or not any(
        library.is_file() for library in libdir.glob("libstd-*.rlib")
    ):
        raise ValueError(f"Install the pinned Rust standard library for {target}")


def native_msvc_environment(architecture, environment=None, *, target_architecture=None):
    """Select native MSVC host tools for a Windows target."""
    target = architecture if target_architecture is None else target_architecture
    if not isinstance(target, str) or target not in MSVC_TARGETS:
        raise ValueError("Select MSVC target arm64 or x64")
    if architecture != host_architecture():
        raise ValueError("Use an explicitly selected target-native Windows worker")
    env, tools, _ = windows_msvc.select_environment(
        architecture, target, os.environ if environment is None else environment
    )
    windows_msvc.configure_cargo_target(env, target, tools, use_compiler=target != architecture)
    return env, tools["link.exe"].parent


def _use_static_crt(env):
    flags = rustflags(env)
    static_crt = "-Ctarget-feature=+crt-static"
    if not flags or flags[-1] != static_crt:
        flags.append(static_crt)
    env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(flags)


def supports_target(host, target):
    return host == target or (host, target) == ("arm64", "x64")


@contextmanager
def pe_inspector(
    *, cwd=None, env=None, target=None, digest=None, header_digest=None, pe_header_digest=None
):
    """Compile the pinned PE inspector on demand for one acceptance transaction."""
    root = cargo_tools.source_root()
    rustc = env.get("RUSTC", "rustc") if env else "rustc"
    env = dict(os.environ if env is None else env)
    cwd = cwd or Path.cwd()
    with workspaces.temporary_workspace(None, prefix="sdk-pe-") as work:
        executable = work.resolve() / (
            "sdk-windows-pe.exe" if os.name == "nt" else "sdk-windows-pe"
        )

        def validate_executable(path):
            if target is not None:
                architecture = next(key for key, value in MSVC_TARGETS.items() if value == target)
                require_pe_machine(path, architecture)
                print(f"Compiled PE inspector for {target}.", flush=True)

        tool, digests = rust_tools.standalone_tool_with_modules(
            root / PE_INSPECTOR,
            executable,
            (
                ("c_header", root / rust_tools.C_HEADER_SOURCE),
                ("pe_header", root / rust_tools.PE_HEADER_SOURCE),
            ),
            label="Windows PE inspector",
            cwd=cwd,
            env=env,
            rustc=rustc,
            target=target,
            validate_executable=validate_executable,
        )
        if any(
            expected is not None and expected != actual
            for expected, actual in zip(
                (digest, header_digest, pe_header_digest), digests, strict=True
            )
        ):
            raise ValueError("The Windows PE inspector differs from its build input")
        yield _PEInspector(tool, executable, target)


def inspect_pe(
    path,
    machine,
    symbols,
    *,
    allow_import=None,
    require_static_crt=False,
    cwd=None,
    env=None,
    target=None,
    digest=None,
):
    """Validate a single PE32+ DLL using the pinned, dependency-free Rust inspector."""
    with pe_inspector(cwd=cwd, env=env, target=target, digest=digest) as inspect:
        return inspect(
            path, machine, symbols, allow_import=allow_import, require_static_crt=require_static_crt
        )


def _inspect_library(builder, path, architecture, inspector):
    return inspector.inspect_c_header(
        path,
        MSVC_MACHINES[architecture],
        builder.abi_headers(windows=True),
        builder.symbol_prefix,
        require_static_crt=True,
    )


def tool_inputs():
    source = Path(__file__).resolve()
    root = cargo_tools.source_root(package=source.parent)
    support = (
        source.with_name("workspaces.py"),
        source.with_name("rust_tools.py"),
        source.with_name("windows_msvc.py"),
    )
    return tool_input_hashes(source, *support) | hashes(
        [
            root / PE_INSPECTOR,
            root / rust_tools.C_HEADER_SOURCE,
            root / rust_tools.PE_HEADER_SOURCE,
        ],
        root,
    )


def _output(builder, architecture, output_root):
    if architecture not in ("arm64", "x64"):
        raise ValueError("Select arm64 or x64 explicitly")
    parent = (
        Path(output_root) if output_root is not None else builder.root / ".native-build/windows"
    )
    boundary = (builder.root / ".native-build").resolve()
    if not parent.resolve().is_relative_to(boundary) or parent.is_symlink():
        raise ValueError("Windows output must stay in the SDK native build directory")
    target = MSVC_TARGETS[architecture]
    return parent / ("win-" + architecture), target


def _native_tool_environment(environment):
    if sys.platform == "win32" and environment:
        host = environment.get("VSCMD_ARG_HOST_ARCH", "").lower()
        selected = environment.get("VSCMD_ARG_TGT_ARCH", "").lower()
        if host in MSVC_TARGETS and selected in MSVC_TARGETS and selected != host:
            # Host tools link against host libraries, even for a cross-built DLL.
            environment, _ = native_msvc_environment(host, environment)
    return environment


def _cargo_receipt(cwd, environment, expected_sha256, *, target=None):
    host_environment = _native_tool_environment(environment)
    if host_environment is not environment:
        target = MSVC_TARGETS[host_environment["VSCMD_ARG_HOST_ARCH"].lower()]
    return cargo_build_receipt(
        cwd=cwd,
        env=host_environment or None,
        target=target,
        expected_sha256=expected_sha256,
    )


def verify_artifact(
    builder,
    architecture="arm64",
    *,
    output_root=None,
    source_inputs=None,
    inspect=None,
    environment=None,
    receipt_tool=None,
):
    """Verify retained bytes, source/tool policy and optional PE/dependency contracts.

    SDKs may select one output root per library and provide stricter inspection.
    Supplying an environment also verifies the current locked dependency sources.
    This never executes a DLL or claims runtime acceptance.
    """
    destination, _ = _output(builder, architecture, output_root)
    receipt_bytes = (destination / "native-build.json").read_bytes()
    receipt = json.loads(receipt_bytes.decode("utf-8"))
    _verify_receipt(
        builder,
        destination,
        architecture,
        receipt,
        expected_receipt_sha256=hashlib.sha256(receipt_bytes).hexdigest(),
        receipt_tool=receipt_tool,
        source_inputs=source_inputs,
        inspect=inspect,
        environment=environment,
    )
    return destination, receipt


def _verify_receipt(
    builder,
    destination,
    architecture,
    receipt,
    *,
    expected_receipt_sha256,
    receipt_tool=None,
    source_inputs=None,
    inspect=None,
    environment=None,
    dependency_proof=None,
    verified_contract=None,
    stage_images=(),
    before_staging=None,
):
    if stage_images and verified_contract is None:
        raise ValueError("Staging requires the accepted Windows PE contract")
    target = MSVC_TARGETS[architecture]
    tools = tool_inputs()
    if (
        receipt.get("schema") != 2
        or receipt.get("target") != target
        or receipt.get("inputs") != (source_inputs or builder.build_sources)()
        or receipt.get("toolInputs") != tools
    ):
        raise ValueError("Windows native sources or build contract changed")
    if not receipt.get("compiler", "").startswith("rustc " + builder.compiler + " "):
        raise ValueError("Windows native compiler differs from its pin")
    host_env = _native_tool_environment(environment)
    capture_inventory = partial(output_inventory, builder.root, env=host_env)
    host_target = (
        MSVC_TARGETS[host_env["VSCMD_ARG_HOST_ARCH"].lower()]
        if host_env is not environment
        else None
    )
    with (
        nullcontext(receipt_tool)
        if receipt_tool is not None
        else _cargo_receipt(
            builder.root, host_env, tools[CARGO_BUILD_RECEIPT.as_posix()], target=host_target
        )
    ) as tool:
        verify_units(
            receipt.get("cargoBuild"),
            receipt.get("dependencies"),
            [target],
            builder.package,
            builder.library,
            receipt_tool=tool,
        )
    if not stage_images:
        _verify_output_hashes(
            destination,
            receipt.get("outputs"),
            expected_receipt_sha256,
            capture_inventory=capture_inventory,
        )
    if verified_contract is None:
        library = destination / (builder.library + ".dll")
        if inspect is not None:
            verified_contract = inspect(library)
        else:
            with pe_inspector(
                cwd=builder.root,
                env=environment,
                digest=tools[PE_INSPECTOR.as_posix()],
                header_digest=tools[rust_tools.C_HEADER_SOURCE.as_posix()],
                pe_header_digest=tools[rust_tools.PE_HEADER_SOURCE.as_posix()],
            ) as scanner:
                verified_contract = _inspect_library(builder, library, architecture, scanner)
    versions = receipt.get("abiVersions")
    if (
        not isinstance(versions, dict)
        or any(type(value) is not int for value in versions.values())
        or versions != verified_contract.abi_versions
        or receipt.get("abiProbeArchitecture") != architecture
    ):
        raise ValueError("Windows native ABI receipt differs from the public headers or target")
    if (
        receipt.get("inspection") != verified_contract.inspection
        or receipt.get("exports") != verified_contract.inspection["exports"]
    ):
        raise ValueError("Windows native inspection differs from its receipt")
    expected_dependencies = receipt.get("dependencies")
    if dependency_proof is not None:
        dependencies = dependency_proof()
    elif environment is not None:
        dependencies = builder.dependency_provenance(
            environment, targets=[target], notice_env=host_env
        )
    else:
        dependencies = expected_dependencies
    if dependencies != expected_dependencies:
        raise ValueError("Windows native dependency source differs from its receipt")
    if stage_images:
        # Verify the published files after Cargo and the caller's source checks,
        # so the C fixture can use the verified copy without rescanning the build.
        if before_staging is not None:
            before_staging()
        _verify_output_hashes(
            destination,
            receipt.get("outputs"),
            expected_receipt_sha256,
            stage_images,
            capture_inventory=capture_inventory,
        )


def output_inventory(root, directory, *, env=None):
    """Capture exact Windows native output bytes using the locked Rust helper."""
    directory = Path(directory)
    result = cargo_tools.run(
        root,
        "cargo-registry",
        ["native-output-inventory", directory],
        env=_notice_environment(os.environ if env is None else env, offline=True),
        capture_output=True,
    )
    if result.returncode:
        raise ValueError("Windows native artifact inventory failed")
    inventory = json.loads(result.stdout)
    # Preserve Python's literal link spelling, including Windows path prefixes.
    return inventory["files"] | hashes((directory / name for name in inventory["links"]), directory)


def _verify_output_hashes(
    destination, expected, expected_receipt_sha256, stage_images=(), *, capture_inventory
):
    identities = {}
    for staged in stage_images:
        source = destination / staged.name
        if not source.is_file() and not source.is_symlink():
            raise ValueError("Windows native artifact differs from its receipt")
        identities[source] = _native_file_identity(source)
        with source.open("rb") as original, staged.open("xb") as target:
            shutil.copyfileobj(original, target)

    # Check the complete published inventory once all image copies have finished.
    # Acceptance checks the private candidate's own inventory before compiling.
    outputs = capture_inventory(destination)
    if outputs.pop("native-build.json", None) != expected_receipt_sha256:
        raise ValueError("The Windows native receipt changed during verification")
    for source, identity in identities.items():
        if _native_file_identity(source) != identity:
            raise ValueError(f"Windows native file changed during staging: {source.name}")
    if expected != outputs:
        raise ValueError("Windows native artifact differs from its receipt")


def _native_file_identity(path):
    path = path.absolute()
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or path.resolve(strict=True) != path
    ):
        raise ValueError(f"Expected an ordinary Windows native file: {path.name}")
    return info.st_dev, info.st_ino, info.st_mode


def probe_abi(
    builder, library, import_library, tools, env, architecture, *, expected_sha256, abi_versions
):
    """Execute only version getters with the exact staged target DLL bytes."""
    with workspaces.temporary_workspace(library.parent.parent, prefix="abi-") as work:
        dll = stage_native(library, work / library.name, expected_sha256=expected_sha256[0])
        lib = stage_native(
            import_library, work / import_library.name, expected_sha256=expected_sha256[1]
        )
        executable = builder.compile_abi_probe(
            work / "probe.exe",
            compiler=[tools / "cl.exe"],
            libraries=[lib],
            env=env,
            windows=True,
            flags=["/MT"],
            abi_versions=abi_versions,
        )
        require_pe_machine(executable, architecture)
        if (file_sha256(dll), file_sha256(lib)) != expected_sha256:
            raise ValueError("Windows DLL or import library changed before the ABI probe ran")
        builder.run_abi_probe(executable, env)
        if (file_sha256(dll), file_sha256(lib)) != expected_sha256 or (
            file_sha256(library),
            file_sha256(import_library),
        ) != expected_sha256:
            raise ValueError("Windows DLL or import library changed during the ABI probe")


def build_library(
    builder,
    env,
    tools=None,
    architecture="arm64",
    *,
    output_root=None,
    native_host=None,
    source_inputs=None,
    inspect=None,
    stage_extra=None,
):
    """Build/stage/publish one library under a checkout-wide lock.

    SDK callbacks own extra layout and PE/import policy. The staging callback
    receives the stage path and a read-only mapping of checkout-relative notice
    filenames to original bytes. The common mechanism owns pinned compilation,
    source and dependency drift checks, receipts and rollback.
    Compilation produces a candidate for the separate Windows acceptance checks.
    """
    with _built_artifact(
        builder,
        env,
        tools,
        architecture,
        output_root=output_root,
        native_host=native_host,
        source_inputs=source_inputs,
        inspect=inspect,
        stage_extra=stage_extra,
    ) as build:
        return build.path


@contextmanager
def _built_artifact(
    builder,
    env,
    tools,
    architecture,
    *,
    output_root,
    native_host,
    source_inputs,
    inspect,
    stage_extra,
    receipt_tool=None,
    expected_tool_inputs=None,
):
    """Retain the receipt verifier after releasing the build lock."""
    if sys.platform != "win32":
        raise ValueError("A native Windows worker is required to build a Windows DLL")
    destination, target = _output(builder, architecture, output_root)
    parent = destination.parent
    env = dict(env, CARGO_TARGET_DIR=str(parent / "target"), CARGO_PROFILE_RELEASE_STRIP="none")
    compiler_host = target
    if native_host is not None:
        if not supports_target(native_host, architecture):
            raise ValueError("Select native MSVC for the native Windows target or x64 on ARM64")
        if host_architecture() != native_host:
            raise ValueError(f"Use native {native_host.upper()} Windows to build {architecture}")
        verified, _ = windows_msvc.verify_msvc_selection(env, None, native_host, architecture)
        windows_msvc.configure_cargo_target(
            env, architecture, verified, use_compiler=architecture != native_host
        )
        selected = verified["link.exe"].parent
        if tools is not None and Path(tools).resolve() != selected.resolve():
            raise ValueError("MSVC tools differ from the selected Windows host and target")
        tools = selected
        compiler_host = MSVC_TARGETS[native_host]
        env["RUSTUP_AUTO_INSTALL"] = "0"
    rustc = rust_tools.select_build_rustc(
        builder.root, env, compiler="rustc" if native_host else None
    )
    _use_static_crt(env)
    inputs_for = source_inputs or (lambda: builder.build_sources())
    with ExitStack() as resources:
        with build_lock(builder.root / ".native-build"):
            tools_before = tool_inputs()
            if expected_tool_inputs is not None and tools_before != expected_tool_inputs:
                raise ValueError("Native build tooling changed during Windows acceptance")
            toolchain = {"backend": "msvc"}
            notice_env = _native_tool_environment(env)
            runtime_files, compiler = builder.capture_runtime_notices(notice_env)
            if not compiler.report.startswith("rustc " + builder.compiler + " ") or (
                [line for line in compiler.report.splitlines() if line.startswith("host:")]
                != [f"host: {compiler_host}"]
            ):
                raise ValueError("Use the pinned native Rust compiler")
            if compiler_host != target:
                require_rust_target_stdlib(
                    subprocess.check_output(
                        [rustc, "--print", "target-libdir", "--target", target],
                        cwd=builder.root,
                        env=env,
                        text=True,
                    ).strip(),
                    target,
                )
            if native_host is not None:
                toolchain.update(host=compiler_host, target=target)
            inputs = inputs_for()
            graph, notice_graph = builder.prepare_dependencies(
                env, targets=[target], windows_target=target, notice_env=notice_env
            )
            registry = builder.capture_registry(graph, notice_graph, env=notice_env)
            dependencies = graph.configure_remaps(
                env, sysroot=compiler.sysroot, registry_snapshot=registry
            )
            notices = builder.capture_notices(registry, runtime_files)
            library = (
                Path(env["CARGO_TARGET_DIR"]) / target / "release" / (builder.library + ".dll")
            )
            if receipt_tool is None:
                receipt_tool = resources.enter_context(
                    _cargo_receipt(
                        builder.root,
                        notice_env,
                        tools_before[CARGO_BUILD_RECEIPT.as_posix()],
                        target=compiler_host,
                    )
                )
            units = compile_units(
                graph=graph,
                target=target,
                library=library,
                env=env,
                rustc_args=("-Clink-arg=/Brepro",),
                receipt_tool=receipt_tool,
            )
            # Verify the compiled dependency inputs before the staged DLL can be loaded.
            offline_notice_env = dict(notice_env, CARGO_NET_OFFLINE="true")
            compiled_graph = CargoDependencies(
                builder.root, [builder.package], [target], env, helper_env=offline_notice_env
            )
            compiled_registry = builder.capture_registry(
                compiled_graph, env=notice_env, offline=True
            )
            if (
                inputs_for() != inputs
                or compiled_graph.provenance(registry_snapshot=compiled_registry) != dependencies
                or any(
                    registry.cache_ids.get(package) != cache_id
                    for package, cache_id in compiled_registry.cache_ids.items()
                )
            ):
                raise ValueError("Native sources or dependencies changed during the Windows build")
            verify_units(
                {target: units},
                dependencies,
                [target],
                builder.package,
                builder.library,
                receipt_tool=receipt_tool,
            )
            parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                previous = json.loads((destination / "native-build.json").read_text())
                owned = set(previous["outputs"]) | {"native-build.json"}
                resolved = destination.resolve()
                if (
                    previous.get("target") != target
                    or {
                        (path.parent.resolve() / path.name).relative_to(resolved).as_posix()
                        for path in files(destination)
                    }
                    != owned
                ):
                    raise ValueError("Windows output contains files outside its previous receipt")
            with workspaces.temporary_workspace(parent, prefix="stage-") as temporary:
                stage = temporary / destination.name
                stage.mkdir()
                staged_dll = stage / library.name
                staged_lib = staged_dll.with_suffix(".dll.lib")
                images = (staged_dll, staged_lib)
                digests = []
                for source, image in zip(
                    (library, library.with_suffix(".dll.lib")), images, strict=True
                ):
                    with source.open("rb") as original, image.open("xb") as copy:
                        digests.append(copy_sha256(original, copy))
                expected = tuple(digests)
                identities = tuple(_native_file_identity(path) for path in images)

                def verify_staged_image_identities():
                    if tuple(_native_file_identity(path) for path in images) != identities:
                        raise ValueError("Staged Windows DLL or import library changed")

                pdb = library.with_suffix(".pdb")
                if pdb.exists():
                    shutil.copyfile(pdb, stage / pdb.name)
                if stage_extra:
                    stage_extra(stage, MappingProxyType(notices))
                    verify_staged_image_identities()
                    if tuple(file_sha256(path) for path in images) != expected:
                        raise ValueError("Staged Windows DLL or import library changed")
                else:
                    for name, content in notices.items():
                        path = stage / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        with path.open("xb") as output:
                            output.write(content)

                if inspect is not None:
                    contract = inspect(staged_dll)
                else:
                    with pe_inspector(
                        cwd=builder.root,
                        env=env,
                        target=target,
                        digest=tools_before[PE_INSPECTOR.as_posix()],
                        header_digest=tools_before[rust_tools.C_HEADER_SOURCE.as_posix()],
                        pe_header_digest=tools_before[rust_tools.PE_HEADER_SOURCE.as_posix()],
                    ) as scanner:
                        contract = _inspect_library(builder, staged_dll, architecture, scanner)
                verify_staged_image_identities()
                # The probe verifies the staged bytes while preparing its own copies.
                probe_abi(
                    builder,
                    staged_dll,
                    staged_lib,
                    tools,
                    env,
                    architecture,
                    expected_sha256=expected,
                    abi_versions=contract.abi_versions,
                )
                if inputs_for() != inputs:
                    raise ValueError("Native sources changed during Windows staging")
                if tool_inputs() != tools_before:
                    raise ValueError("Native build tooling changed during Windows staging")
                capture_inventory = partial(output_inventory, builder.root, env=notice_env)
                outputs = capture_inventory(stage)
                if tuple(outputs.get(path.name) for path in images) != expected:
                    raise ValueError("Staged Windows DLL or import library changed")
                receipt = dict(
                    schema=2,
                    target=target,
                    architecture=architecture,
                    compiler=compiler.report,
                    inputs=inputs,
                    dependencies=dependencies,
                    cargoBuild={target: units},
                    toolInputs=tools_before,
                    outputs=outputs,
                    inspection=contract.inspection,
                    exports=contract.inspection["exports"],
                    abiVersions=contract.abi_versions,
                    abiProbeArchitecture=architecture,
                    toolchain=toolchain,
                    crt="static",
                    windowsRuntimeTested=False,
                )
                receipt_path = stage / "native-build.json"
                write_json(receipt_path, receipt)
                receipt_bytes = receipt_path.read_bytes()
                if json.loads(receipt_bytes) != receipt:
                    raise ValueError("Staged Windows native receipt changed")
                receipt_sha256 = hashlib.sha256(receipt_bytes).hexdigest()

                def verify_dependencies():
                    runtime_after, compiler_after = builder.capture_runtime_notices(
                        notice_env, offline=True
                    )
                    installed_graph, installed_notice_graph = builder.prepare_dependencies(
                        env, targets=[target], windows_target=target, notice_env=offline_notice_env
                    )
                    installed_registry = builder.capture_registry(
                        installed_graph, installed_notice_graph, env=notice_env, offline=True
                    )
                    if (
                        installed_registry != registry
                        or compiler_after != compiler
                        or builder.capture_notices(installed_registry, runtime_after) != notices
                    ):
                        raise ValueError(
                            "Native dependencies, compiler or notices changed during Windows staging"
                        )
                    return installed_graph.provenance(registry_snapshot=installed_registry)

                def verify_publication():
                    installed_receipt = destination / receipt_path.name
                    _native_file_identity(installed_receipt)
                    _verify_receipt(
                        builder,
                        destination,
                        architecture,
                        receipt,
                        receipt_tool=receipt_tool,
                        source_inputs=inputs_for,
                        dependency_proof=verify_dependencies,
                        environment=notice_env,
                        expected_receipt_sha256=receipt_sha256,
                        verified_contract=contract,
                    )
                    if (
                        tuple(_native_file_identity(destination / p.name) for p in images)
                        != identities
                    ):
                        raise ValueError("Installed Windows DLL or import library changed identity")

                publish(stage, destination, verify_publication)
        yield _PublishedBuild(
            destination, receipt, receipt_sha256, receipt_tool, contract, notice_env
        )
