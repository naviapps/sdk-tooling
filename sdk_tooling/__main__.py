"""Build, check and package native SDKs."""

import argparse
import os
import subprocess
import sys
from pathlib import Path


def _xcframework(args, *, root):
    from .c_headers import prepare_generated
    from .registry_sources import RegistryArchiveIndex
    from .rust_tools import select_build_rustc
    from .xcframework import (
        framework_inspector,
        framework_receipt_sessions,
        xcframework,
        xcframeworks,
    )

    root = args.root or root
    prepare_generated(root, product=args.product, verify=args.verify)
    products = [xcframework(root, args.product)] if args.product else xcframeworks(root).values()
    archive_index = RegistryArchiveIndex()
    env = None
    if not args.verify:
        env = os.environ.copy()
        select_build_rustc(root, env)
    with (
        framework_inspector(cwd=root, env=env) as inspector,
        framework_receipt_sessions() as receipt_session,
    ):
        for product in products:
            if args.verify:
                product.verify(inspector=inspector, receipt_session=receipt_session)
                continue
            if args.ensure:
                if any(
                    path.is_symlink()
                    for path in (product.artifact.parent, product.artifact, product.receipt)
                ):
                    raise ValueError("XCFramework and receipt must use ordinary local paths")
                try:
                    product.verify(env, inspector=inspector, receipt_session=receipt_session)
                except (
                    AttributeError,
                    FileNotFoundError,
                    KeyError,
                    TypeError,
                    ValueError,
                    subprocess.CalledProcessError,
                ) as error:
                    print(f"Rebuilding {product.module}: {error}", file=sys.stderr)
                else:
                    continue
            product.build(
                env,
                inspector=inspector,
                archive_index=archive_index,
                receipt_session=receipt_session,
            )
    return 0


def _retain_rust_notices(args, *, root):
    from .cargo import retain_runtime_notices
    from .native_plan import product_options, select_product

    root, products = product_options(root)
    product = select_product(products, args.product)
    retain_runtime_notices(
        root, {}, source=args.source, notice_directory=product.get("notice_directory", "ThirdParty")
    )


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["windows"] and argv[1:] not in (["-h"], ["--help"]):
        from .hosted_windows import run

        return run(Path.cwd(), argv[1:])

    if len(argv) > 1 and argv[0] == "python" and argv[1:] not in (["-h"], ["--help"]):
        from .adapters import python_command

        root = Path.cwd()
        return subprocess.run(python_command(root, *argv[1:]), cwd=root).returncode

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    from . import (
        binding_checks,
        c_headers,
        clean,
        distribution,
        quality,
        sdk_checks,
        xcframework_archive,
    )

    command = commands.add_parser(
        "quality", help="Check or format first-party source without building the product"
    )
    quality.add_arguments(command)
    command.set_defaults(handler=quality.run_operation)
    command = commands.add_parser("clean", help="Remove declared local SDK build directories")
    command.add_argument("paths", nargs="+", help="Checkout-relative ignored build directories")
    command.set_defaults(handler=clean.clean)
    command = commands.add_parser(
        "retain-rust-notices", help="Retain notices from a verified public Rust release"
    )
    command.add_argument(
        "--source", type=Path, required=True, help="Verified release tree or manifest directory"
    )
    command.add_argument("--product", help="Select a declared native product")
    command.set_defaults(handler=_retain_rust_notices)
    command = commands.add_parser(
        "xcframework", help="Build or verify macOS XCFrameworks declared in sdk-tooling.toml"
    )
    command.add_argument("root", nargs="?", type=Path)
    command.add_argument("--product", help="Select a declared native product")
    mode = command.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true")
    mode.add_argument("--ensure", action="store_true", help="Reuse verified local frameworks")
    command.set_defaults(handler=_xcframework)
    command = commands.add_parser(
        "xcframework-archive", help="Archive verified XCFrameworks and native build receipts"
    )
    command.add_argument("--output", type=Path, required=True, help="New directory outside the SDK")
    command.add_argument("--revision", help="Exact SDK commit; defaults to HEAD")
    command.set_defaults(handler=xcframework_archive.archive_command)
    c_headers.add_command(commands)
    distribution.add_command(commands)
    sdk_checks.add_commands(commands)
    binding_checks.add_commands(commands)
    commands.add_parser(
        "windows",
        help="Run declared Windows x64 acceptance or an SDK-owned fixture",
        usage="sdk-tooling windows {accept | SCRIPT [ARGS ...]}",
    )
    commands.add_parser("python", help="Run an SDK-owned Python fixture or -m module")
    args = parser.parse_args(argv)
    if handler := getattr(args, "handler", None):
        return handler(args, root=Path.cwd()) or 0
    parser.error("Specify an SDK Python script or -m module")


if __name__ == "__main__":
    sys.exit(main())
