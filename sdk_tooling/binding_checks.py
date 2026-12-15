"""Check SDK-owned C layout and ownership fixtures."""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import c_compiler, c_headers
from .ffi import WINDOWS_X64_TARGET
from .manifest import DEFAULT_FFI, product_options
from .sdk_checks import _boolean, _inside, _section
from .workspaces import temporary_workspace
from .xcframework import xcframeworks

MACOS_CLANG = ("xcrun", "clang")


def _fixture_parser():
    parser = argparse.ArgumentParser(
        prog="sdk-tooling check-binding c",
        description="Check this SDK's C layout and ownership fixtures.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--library", type=Path, help="Accepted framework Mach-O or macOS dylib")
    mode.add_argument(
        "--xcframework", action="store_true", help="Check every prepared macOS XCFramework product"
    )
    mode.add_argument(
        "--windows-layout", action="store_true", help="Cross-check all Windows x64 C layouts"
    )
    return parser


def _framework(root):
    paths = _section(root, "rust_c")
    framework = _inside(root, paths["c"]["framework"], "rust_c.c.framework")
    if framework.suffix != ".framework":
        raise ValueError("rust_c.c.framework must select a framework bundle")
    return framework / framework.stem


def _workspace(root):
    parent = (root / ".native-build").resolve()
    parent.mkdir(parents=True, exist_ok=True)
    return temporary_workspace(parent, prefix="c-consumer-")


def _check_layout(ffi, compiler, *, flags):
    subprocess.run(
        [
            *compiler,
            "-std=c11",
            *flags,
            "-I",
            ffi / "include",
            "-fsyntax-only",
            ffi / "tests/c/layout.c",
        ],
        check=True,
    )


def _check_ownership(ffi, source, output, *, libraries, rpath, standard="c11", flags=()):
    env = dict(os.environ)
    c_compiler.compile_c(
        source,
        output=output,
        include_dirs=(ffi / "include",),
        compiler=MACOS_CLANG,
        standard=standard,
        libraries=libraries,
        flags=("-Xlinker", "-rpath", "-Xlinker", str(rpath), *flags),
        env=env,
        cwd=output.parent,
    )
    subprocess.run([str(output)], cwd=output.parent, env=env, check=True)


def _check_windows_layout(root):
    root, products = product_options(root)
    if not (clang := shutil.which("clang")):
        print("Clang unavailable. Run Windows native acceptance to check C layouts.")
        return
    compiler = (clang, "--target=" + WINDOWS_X64_TARGET)
    for options in products.values():
        _check_layout(root / options.get("ffi", DEFAULT_FFI), compiler, flags=("-ffreestanding",))


def _check_xcframeworks(root):
    products = xcframeworks(root)
    artifacts = Path(os.environ.get("ARTIFACTS", root / "Artifacts")).resolve()
    with _workspace(root) as work:
        for name, product in products.items():
            _check_layout(product.ffi, MACOS_CLANG, flags=("-Wall", "-Wextra", "-Werror"))
            framework = artifacts / product.artifact.name / "macos-arm64_x86_64"
            _check_ownership(
                product.ffi,
                product.ffi / "tests/c/ownership.c",
                work / name,
                libraries=("-framework", product.module),
                rpath=framework,
                flags=("-fsanitize=address", "-F", framework),
            )


def _check_library(root, override):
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
    library = (override or default_library).resolve(strict=True)
    framework = next((path for path in library.parents if path.suffix == ".framework"), None)
    rpath = framework.parent if framework else library.parent
    with _workspace(root) as work:
        _check_ownership(
            ffi,
            source,
            work / "abi",
            standard=macos_c_standard,
            libraries=(library,),
            rpath=rpath,
            flags=("-fsanitize=address",) if macos_address_sanitizer else (),
        )
    print(f"{root.name} C ABI fixture passed.")


def run_check(*, root, argv):
    args = _fixture_parser().parse_args(argv)
    if args.windows_layout:
        _check_windows_layout(root)
        return
    if sys.platform != "darwin":
        raise ValueError(
            "C binding checks require macOS. On Windows, run the SDK's acceptance command."
        )
    root = Path(root).resolve(strict=True)
    if args.xcframework:
        _check_xcframeworks(root)
    else:
        _check_library(root, args.library)


def _dispatch(args, *, root):
    run_check(root=root, argv=args.options)


def add_commands(commands):
    parser = commands.add_parser("check-binding", help="Run an SDK's C ABI fixtures")
    parser.add_argument("kind", choices=("c",))
    parser.add_argument(
        "options", nargs=argparse.REMAINDER, help="Arguments for the selected fixture"
    )
    parser.set_defaults(handler=_dispatch)
