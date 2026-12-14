"""Check an SDK C fixture against its accepted native library."""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from . import artifacts, c_compiler, c_headers, windows
from .sdk_checks import _boolean, _inside, _section
from .workspaces import temporary_workspace


def _fixture_parser():
    parser = argparse.ArgumentParser(
        prog="sdk-tooling check-binding c",
        description="Compile and execute this SDK's C ownership fixture.",
    )
    parser.add_argument("--library", type=Path, help="Accepted framework Mach-O or Windows DLL")
    parser.add_argument(
        "--windows-architecture",
        choices=tuple(windows.MSVC_TARGETS),
        help="Windows fixture target. x64 can run under emulation on ARM64",
    )
    return parser


def check_c(
    *,
    source,
    include_dirs,
    library,
    work_parent,
    argv=None,
    windows_x64=False,
    macos_c_standard="c11",
    macos_address_sanitizer=False,
):
    args = _fixture_parser().parse_args(argv)
    if windows_x64 and args.windows_architecture not in (None, "x64"):
        raise ValueError("This SDK tests its C fixture on Windows x64")
    host = windows.host_architecture() if sys.platform == "win32" else None
    if args.windows_architecture and host is None:
        raise ValueError("--windows-architecture requires a Windows host")
    target = args.windows_architecture or ("x64" if windows_x64 and host else None)
    architecture = target or host
    if not windows.supports_target(host, architecture):
        raise ValueError("The C fixture requires a matching native Windows host or x64 emulation")
    library = (args.library or Path(library)).resolve(strict=True)
    work_parent = Path(work_parent).resolve()
    work_parent.mkdir(parents=True, exist_ok=True)
    with temporary_workspace(work_parent, prefix="c-consumer-") as work:
        if architecture:
            import_library = library.with_suffix(".dll.lib")
            if not import_library.is_file():
                raise ValueError("The accepted DLL's MSVC import library is required")
            staged = artifacts.stage_native(library, work / library.name)
            windows.require_pe_machine(staged, architecture)
            env, tools = windows.native_msvc_environment(host, target_architecture=target)
            executable = work / "abi.exe"
            compiler_options = {
                "compiler": (tools / "cl.exe",),
                "style": "msvc",
                "standard": "c11",
                "libraries": (import_library,),
            }
        elif sys.platform == "darwin":
            env = dict(os.environ)
            framework = next(
                (path for path in library.parents if path.suffix == ".framework"), None
            )
            rpath = framework.parent if framework else library.parent
            executable = work / "abi"
            flags = ("-Xlinker", "-rpath", "-Xlinker", str(rpath))
            if macos_address_sanitizer:
                flags += ("-fsanitize=address",)
            compiler_options = {
                "compiler": ("xcrun", "clang"),
                "standard": macos_c_standard,
                "libraries": (library,),
                "flags": flags,
            }
        else:
            raise ValueError("C acceptance requires native macOS or Windows")
        c_compiler.compile_c(
            source,
            output=executable,
            include_dirs=include_dirs,
            env=env,
            cwd=work,
            **compiler_options,
        )
        if architecture:
            windows.require_pe_machine(executable, architecture)
            env["PATH"] = str(library.parent) + os.pathsep + env.get("PATH", "")
        subprocess.run([str(executable)], cwd=work, env=env, check=True)
    if host != architecture:
        print("Windows x64 C fixture passed under emulation on ARM64.")


def _framework(root):
    paths = _section(root, "rust_c")
    framework = _inside(root, paths["c"]["framework"], "rust_c.c.framework")
    if framework.suffix != ".framework":
        raise ValueError("rust_c.c.framework must select a framework bundle")
    return framework / framework.stem


def run_check(*, root, argv):
    root = Path(root).resolve(strict=True)
    config = _section(root, "bindings")
    ffi = _inside(root, config.get("ffi", "crates/ffi"), "bindings.ffi")
    source = _inside(root, config.get("abi_fixture"), "bindings.abi_fixture")
    windows_x64 = _boolean(config.get("windows_x64", False), "bindings.windows_x64")
    macos_c_standard = config.get("macos_c_standard", "c11")
    if macos_c_standard not in ("c11", "c17"):
        raise ValueError("bindings.macos_c_standard must be c11 or c17")
    macos_address_sanitizer = _boolean(
        config.get("macos_address_sanitizer", False), "bindings.macos_address_sanitizer"
    )
    c_headers.prepare_generated(root)
    check_c(
        source=source,
        include_dirs=(ffi / "include",),
        library=_framework(root),
        work_parent=root / ".native-build",
        argv=argv,
        windows_x64=windows_x64,
        macos_c_standard=macos_c_standard,
        macos_address_sanitizer=macos_address_sanitizer,
    )
    print(f"{root.name} C ABI fixture passed.")


def _dispatch(args, *, root):
    if any(option in ("-h", "--help") for option in args.options):
        _fixture_parser().parse_args(args.options)
    run_check(root=root, argv=args.options)


def add_commands(commands):
    parser = commands.add_parser("check-binding", help="Run an SDK's C ABI fixture")
    parser.add_argument("kind", choices=("c",))
    parser.add_argument(
        "options", nargs=argparse.REMAINDER, help="Arguments for the selected fixture"
    )
    parser.set_defaults(handler=_dispatch)
