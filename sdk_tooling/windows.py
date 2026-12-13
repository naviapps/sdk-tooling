"""Native Windows compiler environment and DLL contract verification; no VM effects."""

import ctypes
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from functools import partial
from pathlib import Path
from types import MappingProxyType

from . import rust_tools, workspaces
from .artifacts import build_lock, file_sha256, files, hashes, publish, stage_native, write_json
from .cargo import rustflags
from .cargo_build import compile_units, verify_units
from .ffi import WINDOWS_X64_TARGET, tool_input_hashes

PE_INSPECTOR = Path("crates/windows-pe/src/main.rs")

MSVC_TARGETS = {
    "arm64": "aarch64-pc-windows-msvc",
    "x64": WINDOWS_X64_TARGET,
}
MSVC_MACHINES = {"arm64": 0xAA64, "x64": 0x8664}
MSVC_COMPONENTS = {
    "arm64": "Microsoft.VisualStudio.Component.VC.Tools.ARM64",
    "x64": "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
}


def _process_machines():
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    query = getattr(kernel, "IsWow64Process2", None)
    if query is None:
        raise ValueError("Windows native acceptance requires IsWow64Process2")
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    query.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.USHORT),
        ctypes.POINTER(wintypes.USHORT),
    ]
    query.restype = wintypes.BOOL
    process, native = wintypes.USHORT(), wintypes.USHORT()
    if not query(kernel.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(native)):
        raise ctypes.WinError(ctypes.get_last_error())
    return process.value, native.value


def _executable_machine(path):
    with Path(path).open("rb") as executable:
        dos = executable.read(64)
        if len(dos) != 64 or dos[:2] != b"MZ":
            raise ValueError(f"Invalid Windows DOS header: {path}")
        executable.seek(struct.unpack_from("<I", dos, 0x3C)[0])
        header = executable.read(6)
    if len(header) != 6 or header[:4] != b"PE\0\0":
        raise ValueError(f"Invalid Windows PE header: {path}")
    return struct.unpack("<H", header[4:])[0]


def require_pe_machine(path, architecture):
    """Require the selected Windows machine before loading or executing a PE image."""
    if _executable_machine(path) != MSVC_MACHINES[architecture]:
        raise ValueError(f"Expected target-native {architecture} PE image: {path}")


def require_rust_target_stdlib(path, target):
    libdir = Path(path)
    if not libdir.is_absolute() or not any(
        library.is_file() for library in libdir.glob("libstd-*.rlib")
    ):
        raise ValueError(f"Install the pinned Rust standard library for {target}")


def host_architecture():
    """Require native ARM64 or x64 Windows Python before running SDK fixtures."""
    if sys.platform != "win32":
        raise ValueError("Use an explicitly selected target-native Windows worker")
    process, native = _process_machines()
    architecture = next(
        (name for name, machine in MSVC_MACHINES.items() if machine == native), None
    )
    # x64 emulation on ARM64 may report an unknown WOW64 process machine.
    if process or architecture is None or _executable_machine(sys.executable) != native:
        raise ValueError(
            "Use an explicitly selected target-native Windows worker with native Python"
        )
    return architecture


def _verify_msvc_libraries(env, vc, target):
    sdk = Path(env.get("WINDOWSSDKDIR", ""))
    version = env.get("WINDOWSSDKVERSION", "").rstrip("\\/")
    if not sdk.is_absolute() or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", version):
        raise ValueError("MSVC developer shell did not select a Windows SDK version")
    directories = [
        Path(value)
        for entry in env.get("LIB", "").split(";")
        if (value := entry.strip().strip('"'))
    ]
    if any(not directory.is_absolute() for directory in directories):
        raise ValueError("Cross-target MSVC requires absolute LIB directories")
    sdk_lib = sdk / "Lib" / version
    for name, expected_directory in (
        ("libcmt.lib", vc / "lib" / target),
        ("libvcruntime.lib", vc / "lib" / target),
        ("libucrt.lib", sdk_lib / "ucrt" / target),
        ("kernel32.lib", sdk_lib / "um" / target),
    ):
        first = next(
            (
                candidate.resolve()
                for directory in directories
                if (candidate := directory / name).is_file()
            ),
            None,
        )
        expected = (expected_directory / name).resolve()
        if first != expected:
            raise ValueError(f"The {target} developer shell must find {name} first at {expected}")


def native_msvc_environment(architecture, environment=None, *, target_architecture=None):
    """Select native MSVC host tools for a Windows target."""
    target_architecture = architecture if target_architecture is None else target_architecture
    if not isinstance(target_architecture, str) or target_architecture not in MSVC_TARGETS:
        raise ValueError("Select MSVC target arm64 or x64")
    if architecture != host_architecture():
        raise ValueError("Use an explicitly selected target-native Windows worker")
    env = {key.upper(): value for key, value in (environment or os.environ).items()}
    env["VSLANG"] = "1033"
    vswhere = Path(env["PROGRAMFILES(X86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
    components = dict.fromkeys(
        MSVC_COMPONENTS[item] for item in (architecture, target_architecture)
    )
    installation = subprocess.check_output(
        [
            str(vswhere),
            "-latest",
            "-products",
            "*",
            "-requires",
            *components,
            "-property",
            "installationPath",
        ],
        env=env,
        text=True,
    ).strip()
    if not installation or any(char in installation for char in '"\r\n\0'):
        raise ValueError("Install the target-native Visual Studio C++ tools")
    command = (
        'call "'
        + installation
        + '\\Common7\\Tools\\VsDevCmd.bat" -no_logo -arch='
        + target_architecture
        + " -host_arch="
        + architecture
        + " && set"
    )
    for line in subprocess.check_output(command, shell=True, text=True, env=env).splitlines():
        key, separator, value = line.partition("=")
        if separator and key:
            env[key.upper()] = value
    return env, _selected_msvc_tools(env, architecture, target_architecture)


def _selected_msvc_tools(env, architecture, target_architecture):
    if (
        env.get("VSCMD_ARG_TGT_ARCH", "").lower() != target_architecture
        or env.get("VSCMD_ARG_HOST_ARCH", "").lower() != architecture
    ):
        raise ValueError("MSVC host/target architecture differs from the selected worker")
    vc = Path(env.get("VCTOOLSINSTALLDIR", ""))
    tools = vc / ("bin/Host" + architecture) / target_architecture
    if not tools.is_absolute():
        raise ValueError("MSVC developer shell did not supply an absolute tools directory")
    for name in ("cl.exe", "link.exe"):
        expected = tools / name
        selected = shutil.which(name, path=env.get("PATH", ""))
        if not selected or Path(selected).resolve() != expected.resolve():
            raise ValueError(
                f"MSVC developer shell did not select {architecture}-hosted {target_architecture} {name}"
            )
        try:
            actual = _executable_machine(expected)
        except OSError as error:
            raise ValueError(f"Cannot read the selected MSVC {name}") from error
        if actual != MSVC_MACHINES[architecture]:
            raise ValueError(f"Expected {architecture}-hosted MSVC {name}")
    triple = MSVC_TARGETS[target_architecture]
    target = triple.replace("-", "_")
    if target_architecture != architecture:
        _verify_msvc_libraries(env, vc, target_architecture)
        # cc-rs checks the literal target triple before the underscore alias.
        aliases = {"cc_" + triple, "cc_" + target}
        for key in tuple(env):
            if key.lower() in aliases:
                del env[key]
        env["CC_" + target] = str(tools / "cl.exe")
    env["CARGO_TARGET_" + target.upper() + "_LINKER"] = str(tools / "link.exe")
    return tools


def _use_static_crt(env):
    flags = rustflags(env)
    static_crt = "-Ctarget-feature=+crt-static"
    if not flags or flags[-1] != static_crt:
        flags.append(static_crt)
    env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(flags)


def supports_target(host, target):
    return host == target or (host, target) == ("arm64", "x64")


def inspect_pe(
    path, machine, symbols, *, allow_import=None, cwd=None, env=None, target=None, digest=None
):
    """Validate a PE32+ DLL using the pinned, dependency-free Rust inspector."""
    source = Path(__file__).resolve().parents[1] / PE_INSPECTOR
    named = sorted(symbols)
    if any("\0" in name for name in named):
        raise ValueError("DLL exports differ from the public C header")
    request = b"".join(name.encode() + b"\0" for name in named)
    rustc = env.get("RUSTC", "rustc") if env else "rustc"
    with workspaces.temporary_workspace(None, prefix="sdk-pe-") as work:
        executable = work / ("sdk-windows-pe.exe" if os.name == "nt" else "sdk-windows-pe")
        with rust_tools.compiled_tool(
            source,
            executable,
            cwd=cwd or Path.cwd(),
            env=env,
            rustc=rustc,
            target=target,
            digest=digest,
            label="The Windows PE inspector",
        ):
            if target is not None:
                architecture = next(key for key, value in MSVC_TARGETS.items() if value == target)
                require_pe_machine(executable, architecture)
            result = subprocess.run(
                [executable, Path(path).absolute(), f"{machine:x}"],
                input=request,
                capture_output=True,
                env=env,
                timeout=120,
            )
            if result.returncode == 2:
                raise ValueError(result.stderr.decode().strip())
            if result.returncode == 1 and result.stderr and not result.stdout:
                raise OSError(result.stderr.decode().strip())
            result.check_returncode()
    imports = result.stdout.decode("ascii").split("\0")[:-1]
    for library in imports:
        if allow_import is not None and not allow_import(library):
            raise ValueError("Unexpected runtime dependency: " + library)
    return {"machine": hex(machine), "exports": named, "imports": imports}


def verify_library(library, headers, symbol_prefix, architecture="arm64", *, inspector=inspect_pe):
    """Verify the native SDK's public ABI and static CRT from the DLL bytes."""
    machine = MSVC_MACHINES[architecture]
    text = "\n".join(Path(header).read_text() for header in headers)
    if not re.fullmatch(r"[A-Za-z_]\w*", symbol_prefix):
        raise ValueError("A C identifier prefix is required")
    expected = set(re.findall(r"\b(" + re.escape(symbol_prefix) + r"\w*)\s*\(", text))
    if not expected:
        raise ValueError("The SDK's C header must declare public exports")
    imports = inspector(Path(library), machine, expected)["imports"]
    if any(re.search(r"vcruntime|msvcp\d|ucrtbase|api-ms-win-crt", name) for name in imports):
        raise ValueError("Native DLL requires a separately installed VC/UCRT runtime")
    return expected


def tool_inputs():
    source = Path(__file__).resolve()
    root = source.parents[1]
    support = (source.with_name("workspaces.py"), source.with_name("rust_tools.py"))
    return tool_input_hashes(source, *support) | hashes([root / PE_INSPECTOR], root)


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


def verify_artifact(
    builder,
    architecture="arm64",
    *,
    output_root=None,
    source_inputs=None,
    inspect=None,
    environment=None,
):
    """Verify retained bytes, source/tool policy and optional PE/dependency contracts.

    SDKs may select one output root per library and provide stricter inspection.
    This never executes a DLL or claims runtime acceptance.
    """
    destination, _ = _output(builder, architecture, output_root)
    receipt = json.loads((destination / "native-build.json").read_text())
    _verify_receipt(
        builder,
        destination,
        architecture,
        receipt,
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
    source_inputs=None,
    inspect=None,
    environment=None,
):
    target = MSVC_TARGETS[architecture]
    receipt_path = destination / "native-build.json"
    if (
        receipt.get("schema") != 2
        or receipt.get("target") != target
        or receipt.get("inputs") != (source_inputs or builder.build_sources)()
        or receipt.get("toolInputs") != tool_inputs()
    ):
        raise ValueError("Windows native sources or build contract changed")
    if not receipt.get("compiler", "").startswith("rustc " + builder.compiler + " "):
        raise ValueError("Windows native compiler differs from its pin")
    verify_units(
        receipt.get("cargoBuild"),
        receipt.get("dependencies"),
        [target],
        builder.package,
        builder.library,
    )
    outputs = hashes([p for p in files(destination) if p != receipt_path], destination)
    if receipt.get("outputs") != outputs:
        raise ValueError("Windows native artifact differs from its receipt")
    versions = receipt.get("abiVersions")
    if (
        not isinstance(versions, dict)
        or any(type(value) is not int for value in versions.values())
        or versions != builder.abi_versions(windows=True)
        or receipt.get("abiProbeArchitecture") != architecture
    ):
        raise ValueError("Windows native ABI receipt differs from the public headers or target")
    if inspect and receipt.get("inspection") != inspect(destination / (builder.library + ".dll")):
        raise ValueError("Windows native inspection differs from its receipt")
    if environment is not None and receipt.get("dependencies") != builder.dependency_provenance(
        environment, targets=[target]
    ):
        raise ValueError("Windows native dependency source differs from its receipt")


def probe_abi(builder, library, import_library, tools, env, architecture):
    """Execute only version getters with the exact staged target DLL bytes."""
    expected = file_sha256(library), file_sha256(import_library)
    with workspaces.temporary_workspace(library.parent.parent, prefix="abi-") as work:
        dll = stage_native(library, work / library.name, expected_sha256=expected[0])
        lib = stage_native(import_library, work / import_library.name, expected_sha256=expected[1])
        executable = builder.compile_abi_probe(
            work / "probe.exe",
            compiler=[tools / "cl.exe"],
            libraries=[lib],
            env=env,
            windows=True,
            flags=["/MT"],
        )
        require_pe_machine(executable, architecture)
        builder.run_abi_probe(executable, env)
        if (file_sha256(dll), file_sha256(lib)) != expected or (
            file_sha256(library),
            file_sha256(import_library),
        ) != expected:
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
    if sys.platform != "win32":
        raise ValueError("A native Windows worker is required to build a Windows DLL")
    destination, target = _output(builder, architecture, output_root)
    parent = destination.parent
    env = dict(env, CARGO_TARGET_DIR=str(parent / "target"), CARGO_PROFILE_RELEASE_STRIP="none")
    compiler_host = target
    rustc = "rustc"
    if native_host is not None:
        if not supports_target(native_host, architecture):
            raise ValueError("Select native MSVC for the native Windows target or x64 on ARM64")
        if host_architecture() != native_host:
            raise ValueError(f"Use native {native_host.upper()} Windows to build {architecture}")
        selected = _selected_msvc_tools(env, native_host, architecture)
        if tools is not None and Path(tools).resolve() != selected.resolve():
            raise ValueError("MSVC tools differ from the selected Windows host and target")
        tools = selected
        compiler_host = MSVC_TARGETS[native_host]
        env["RUSTUP_AUTO_INSTALL"] = "0"
        selected_rustc = shutil.which(rustc, path=env.get("PATH", ""))
        if not selected_rustc:
            raise ValueError("Select the pinned native Rust compiler before building")
        rustc = str(Path(selected_rustc).absolute())
        env["RUSTC"] = rustc
    _use_static_crt(env)
    inputs_for = source_inputs or (lambda: builder.build_sources())
    with build_lock(builder.root / ".native-build"):
        tools_before = tool_inputs()
        toolchain = {"backend": "msvc"}
        compiler = subprocess.check_output(
            [rustc, "--version", "--verbose"], cwd=builder.root, env=env, text=True
        )
        if not compiler.startswith("rustc " + builder.compiler + " ") or (
            f"host: {compiler_host}" not in compiler.splitlines()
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
            env, targets=[target], windows_target=target
        )
        dependencies = graph.configure_remaps(env)
        notices = builder.capture_notices(notice_graph, env)
        library = Path(env["CARGO_TARGET_DIR"]) / target / "release" / (builder.library + ".dll")
        units = compile_units(
            graph=graph,
            target=target,
            library=library,
            env=env,
            rustc_args=("-Clink-arg=/Brepro",),
        )
        inspection = (
            inspect(library)
            if inspect
            else {
                "exports": sorted(
                    verify_library(
                        library,
                        (builder.ffi / "include").rglob("*.h"),
                        builder.symbol_prefix,
                        architecture,
                        inspector=partial(
                            inspect_pe,
                            cwd=builder.root,
                            env=env,
                            target=target,
                            digest=tools_before[PE_INSPECTOR.as_posix()],
                        ),
                    )
                )
            }
        )
        if (
            inputs_for() != inputs
            or builder.dependency_provenance(env, targets=[target]) != dependencies
        ):
            raise ValueError("Native sources or dependencies changed during the Windows build")
        parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            previous = json.loads((destination / "native-build.json").read_text())
            expected = set(previous["outputs"]) | {"native-build.json"}
            resolved = destination.resolve()
            if (
                previous.get("target") != target
                or {
                    (path.parent.resolve() / path.name).relative_to(resolved).as_posix()
                    for path in files(destination)
                }
                != expected
            ):
                raise ValueError("Windows output contains files outside its previous receipt")
        with workspaces.temporary_workspace(parent, prefix="stage-") as temporary:
            stage = temporary / destination.name
            stage.mkdir()
            shutil.copyfile(library, stage / library.name)
            shutil.copyfile(library.with_suffix(".dll.lib"), stage / (library.name + ".lib"))
            pdb = library.with_suffix(".pdb")
            if pdb.exists():
                shutil.copyfile(pdb, stage / pdb.name)
            if stage_extra:
                stage_extra(stage, MappingProxyType(notices))
            else:
                for name, content in notices.items():
                    path = stage / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as output:
                        output.write(content)
            probe_abi(
                builder,
                stage / library.name,
                stage / (library.name + ".lib"),
                tools,
                env,
                architecture,
            )
            if (
                inputs_for() != inputs
                or builder.dependency_provenance(env, targets=[target]) != dependencies
                or builder.capture_notices(notice_graph, env) != notices
            ):
                raise ValueError(
                    "Native sources, dependencies or notices changed during Windows staging"
                )
            if tool_inputs() != tools_before:
                raise ValueError("Native build tooling changed during Windows staging")
            write_json(
                stage / "native-build.json",
                dict(
                    schema=2,
                    target=target,
                    architecture=architecture,
                    compiler=compiler,
                    inputs=inputs,
                    dependencies=dependencies,
                    cargoBuild={target: units},
                    toolInputs=tools_before,
                    outputs=hashes(files(stage), stage),
                    inspection=inspection,
                    exports=inspection["exports"],
                    abiVersions=builder.abi_versions(windows=True),
                    abiProbeArchitecture=architecture,
                    toolchain=toolchain,
                    crt="static",
                    windowsRuntimeTested=False,
                ),
            )
            publish(
                stage,
                destination,
                lambda: verify_artifact(
                    builder,
                    architecture,
                    output_root=output_root,
                    source_inputs=inputs_for,
                    inspect=inspect,
                    environment=env,
                ),
            )
        return destination
