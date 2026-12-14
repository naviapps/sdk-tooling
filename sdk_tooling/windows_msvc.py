"""Select a native MSVC host compiler and verify its Windows target tools."""

import ctypes
import re
import struct
import subprocess
import sys
from pathlib import Path

MSVC_TARGETS = {"arm64": "aarch64-pc-windows-msvc", "x64": "x86_64-pc-windows-msvc"}
MSVC_MACHINES = {"arm64": 0xAA64, "x64": 0x8664}
_MSVC_COMPONENTS = {
    "arm64": "Microsoft.VisualStudio.Component.VC.Tools.ARM64",
    "x64": "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
}


def executable_machine(path):
    """Read the PE machine without loading the executable."""
    with Path(path).open("rb") as executable:
        dos = executable.read(64)
        if len(dos) != 64 or dos[:2] != b"MZ":
            raise ValueError(f"Invalid Windows DOS header: {path}")
        offset = struct.unpack_from("<I", dos, 0x3C)[0]
        if offset < len(dos):
            raise ValueError(f"Invalid Windows PE header offset: {path}")
        executable.seek(offset)
        header = executable.read(6)
    if len(header) != 6 or header[:4] != b"PE\0\0":
        raise ValueError(f"Invalid Windows PE header: {path}")
    return struct.unpack_from("<H", header, 4)[0]


def process_machines():
    """Return the process and native machine types reported by Windows."""
    if sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8:
        raise ValueError("Native acceptance requires 64-bit Windows Python")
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


def host_architecture():
    """Require native ARM64 or x64 Windows Python before running native tooling."""
    if sys.platform != "win32":
        raise ValueError("Use an explicitly selected target-native Windows worker")
    process, native = process_machines()
    architecture = next(
        (name for name, machine in MSVC_MACHINES.items() if machine == native), None
    )
    # x64 emulation on ARM64 may report an unknown WOW64 process machine.
    if process or architecture is None or executable_machine(sys.executable) != native:
        raise ValueError(
            "Use an explicitly selected target-native Windows worker with native Python"
        )
    return architecture


def first_developer_file(search_path, name):
    """Find the first matching file in an ordered absolute developer search path."""
    directories = [
        Path(value) for item in search_path.split(";") if (value := item.strip().strip('"'))
    ]
    if any(not directory.is_absolute() for directory in directories):
        raise ValueError("MSVC developer search paths must use absolute directories")
    return next(
        (file.resolve() for directory in directories if (file := directory / name).is_file()),
        None,
    )


def _require_architectures(env, host, target):
    if (
        env.get("VSCMD_ARG_TGT_ARCH", "").lower() != target
        or env.get("VSCMD_ARG_HOST_ARCH", "").lower() != host
    ):
        raise ValueError("MSVC host/target architecture differs from the selected worker")


def parse_developer_environment(output, host, target):
    """Parse the selected developer shell without retaining its output in logs."""
    env = {}
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if separator and key:
            env[key.upper()] = value
    _require_architectures(env, host, target)
    return env


def verify_msvc_selection(env, installation, host, target, *, include_resources=False):
    """Verify MSVC paths and identities from an initialized developer environment."""
    _require_architectures(env, host, target)
    vc = Path(env.get("VCTOOLSINSTALLDIR", ""))
    if not vc.is_absolute() or (
        installation is not None
        and not vc.resolve().is_relative_to((Path(installation) / "VC/Tools/MSVC").resolve())
    ):
        raise ValueError(
            "MSVC developer shell did not select tools from the Visual Studio installation"
        )
    compiler = vc / "bin" / f"Host{host.upper()}" / target
    search_path = env.get("PATH", "")
    tools = {}
    for name in ("cl.exe", "link.exe"):
        selected = first_developer_file(search_path, name)
        if (
            selected != (compiler / name).resolve()
            or executable_machine(selected) != MSVC_MACHINES[host]
        ):
            raise ValueError(f"Require {host}-hosted {target} MSVC {name} from {compiler}")
        tools[name] = selected

    if host == target and not include_resources:
        return tools, {}

    sdk = Path(env.get("WINDOWSSDKDIR", ""))
    version = env.get("WINDOWSSDKVERSION", "").rstrip("\\/")
    if not sdk.is_absolute() or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", version):
        raise ValueError("MSVC developer shell did not select a Windows SDK version")
    sdk_lib = sdk / "Lib" / version
    libraries = {}
    for name, directory in (
        ("libcmt.lib", vc / "lib" / target),
        ("libvcruntime.lib", vc / "lib" / target),
        ("libucrt.lib", sdk_lib / "ucrt" / target),
        ("kernel32.lib", sdk_lib / "um" / target),
    ):
        selected = first_developer_file(env.get("LIB", ""), name)
        expected = (directory / name).resolve()
        if selected != expected:
            raise ValueError(f"The {target} developer shell must find {name} first at {expected}")
        libraries[name] = selected
    if include_resources:
        # The Windows SDK resource compiler can run under emulation.
        selected = first_developer_file(search_path, "rc.exe")
        sdk_bin = (sdk / "bin" / version).resolve()
        if selected is None or not selected.is_relative_to(sdk_bin):
            raise ValueError(f"The selected Windows SDK must provide rc.exe under {sdk_bin}")
        tools["rc.exe"] = selected
    return tools, libraries


def configure_cargo_target(env, target, tools, *, use_compiler=False, cflags=None):
    """Apply the verified linker and explicit C overrides to one Cargo target."""
    if not isinstance(target, str) or target not in MSVC_TARGETS:
        raise ValueError("Select MSVC target arm64 or x64")
    triple = MSVC_TARGETS[target]
    suffix = triple.replace("-", "_")
    overrides = {}
    if use_compiler:
        overrides["CC"] = str(tools["cl.exe"])
    if cflags is not None:
        overrides["CFLAGS"] = cflags
    values = {f"{name}_{suffix}": value for name, value in overrides.items()}
    values[f"CARGO_TARGET_{suffix.upper()}_LINKER"] = str(tools["link.exe"])
    # cc-rs also recognizes literal triples, and Windows environment names ignore case.
    aliases = {name.upper() for name in values} | {f"{name}_{triple.upper()}" for name in overrides}
    for name in tuple(env):
        if name.upper() in aliases:
            del env[name]
    env.update(values)


def _command_path(path):
    if not path.is_absolute() or any(char in str(path) for char in '"%!\r\n\0'):
        raise ValueError("MSVC requires an absolute tool path without command expansion or quotes")
    return path


def _capture(step, argv, *, env, encoding, command_line=None):
    try:
        return subprocess.check_output(
            argv if command_line is None else command_line,
            env=env,
            encoding=encoding,
            stderr=subprocess.DEVNULL,
            timeout=120,
        )
    except subprocess.CalledProcessError:
        raise ValueError(f"MSVC developer tool selection failed in {step}") from None


def select_environment(host, target, environment, *, capture=None, include_resources=False):
    """Discover the selected Visual Studio toolchain and return its verified environment."""
    if host not in MSVC_TARGETS or target not in MSVC_TARGETS:
        raise ValueError("Select an MSVC host and target of arm64 or x64")
    env = {key.upper(): value for key, value in environment.items()}
    env["VSLANG"] = "1033"
    capture = capture or _capture
    program_files = _command_path(Path(env.get("PROGRAMFILES(X86)", "")))
    vswhere = program_files / "Microsoft Visual Studio/Installer/vswhere.exe"
    components = dict.fromkeys(_MSVC_COMPONENTS[arch] for arch in (host, target))
    installation = capture(
        "01-vswhere",
        [
            str(vswhere),
            "-utf8",
            "-latest",
            "-products",
            "*",
            "-requires",
            *components,
            "-property",
            "installationPath",
        ],
        env=env,
        encoding="utf-8-sig",
    ).strip()
    if not installation:
        raise ValueError(f"Install Visual Studio C++ tools for host {host} and target {target}")
    installation = _command_path(Path(installation))
    developer = installation / "Common7/Tools/VsDevCmd.bat"
    if not developer.is_file():
        raise ValueError("Visual Studio developer environment is missing")
    cmd = _command_path(Path(env.get("SYSTEMROOT", ""))) / "System32/cmd.exe"
    script = f'call "{developer}" -no_logo -arch={target} -host_arch={host} && set'
    output = capture(
        "02-msvc-environment",
        [str(cmd), "/d", "/u", "/s", "/c", script],
        env=env,
        encoding="utf-16-le",
        # cmd.exe requires its own quoting for an embedded quoted batch path.
        command_line=f'"{cmd}" /d /u /s /c "{script}"',
    )
    env.update(parse_developer_environment(output, host, target))
    tools, libraries = verify_msvc_selection(
        env, installation, host, target, include_resources=include_resources
    )
    return env, tools, libraries
