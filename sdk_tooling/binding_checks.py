"""Check an SDK C fixture against its macOS framework or library."""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from . import c_compiler, c_headers
from .sdk_checks import _boolean, _inside, _section
from .workspaces import temporary_workspace


def _fixture_parser():
    parser = argparse.ArgumentParser(
        prog="sdk-tooling check-binding c",
        description="Compile and execute this SDK's macOS C ownership fixture.",
    )
    parser.add_argument("--library", type=Path, help="Accepted framework Mach-O or macOS dylib")
    return parser


def _framework(root):
    paths = _section(root, "rust_c")
    framework = _inside(root, paths["c"]["framework"], "rust_c.c.framework")
    if framework.suffix != ".framework":
        raise ValueError("rust_c.c.framework must select a framework bundle")
    return framework / framework.stem


def run_check(*, root, argv):
    args = _fixture_parser().parse_args(argv)
    if sys.platform != "darwin":
        raise ValueError(
            "C binding checks require macOS. On Windows, run the SDK's acceptance command."
        )
    root = Path(root).resolve(strict=True)
    config = _section(root, "bindings")
    ffi = _inside(root, config.get("ffi", "crates/ffi"), "bindings.ffi")
    source = _inside(root, config.get("abi_fixture"), "bindings.abi_fixture")
    macos_c_standard = config.get("macos_c_standard", "c11")
    if macos_c_standard not in ("c11", "c17"):
        raise ValueError("bindings.macos_c_standard must be c11 or c17")
    macos_address_sanitizer = _boolean(
        config.get("macos_address_sanitizer", False), "bindings.macos_address_sanitizer"
    )
    c_headers.prepare_generated(root)
    default_library = _framework(root)
    library = (args.library or default_library).resolve(strict=True)
    framework = next((path for path in library.parents if path.suffix == ".framework"), None)
    rpath = framework.parent if framework else library.parent
    flags = ("-Xlinker", "-rpath", "-Xlinker", str(rpath))
    if macos_address_sanitizer:
        flags += ("-fsanitize=address",)
    env = dict(os.environ)
    work_parent = (root / ".native-build").resolve()
    work_parent.mkdir(parents=True, exist_ok=True)
    with temporary_workspace(work_parent, prefix="c-consumer-") as work:
        executable = work / "abi"
        c_compiler.compile_c(
            source,
            output=executable,
            include_dirs=(ffi / "include",),
            compiler=("xcrun", "clang"),
            standard=macos_c_standard,
            libraries=(library,),
            flags=flags,
            env=env,
            cwd=work,
        )
        subprocess.run([str(executable)], cwd=work, env=env, check=True)
    print(f"{root.name} C ABI fixture passed.")


def _dispatch(args, *, root):
    run_check(root=root, argv=args.options)


def add_commands(commands):
    parser = commands.add_parser("check-binding", help="Run an SDK's macOS C ABI fixture")
    parser.add_argument("kind", choices=("c",))
    parser.add_argument(
        "options", nargs=argparse.REMAINDER, help="Arguments for the selected fixture"
    )
    parser.set_defaults(handler=_dispatch)
