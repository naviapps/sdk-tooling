"""Build, check and package native SDKs."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path


def _xcframework(args, *, root):
    from .c_headers import prepare_generated
    from .rust_tools import select_build_rustc
    from .xcframework import (
        framework_inspector,
        framework_receipt_sessions,
        xcframework,
        xcframeworks,
    )

    report = os.environ.get("SDK_TOOLING_XCFRAMEWORK_RECEIPTS") if args.ensure else None
    if report is not None:
        report = Path(report)
        if not report.is_absolute():
            raise ValueError("SDK_TOOLING_XCFRAMEWORK_RECEIPTS requires an absolute path")

    root = args.root or root
    prepare_generated(root, product=args.product, verify=args.verify)
    products = [xcframework(root, args.product)] if args.product else xcframeworks(root).values()
    env = None
    if not args.verify:
        env = os.environ.copy()
        select_build_rustc(root, env)
    receipts = {}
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
                    receipts[product.receipt.name] = product.verify(
                        env,
                        inspector=inspector,
                        receipt_session=receipt_session,
                    )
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
            receipts[product.receipt.name] = product.build(
                env,
                inspector=inspector,
                receipt_session=receipt_session,
            )
    if report is not None:
        descriptor = os.open(report, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump({"schema": 1, "receipts": receipts}, output, sort_keys=True)
            output.write("\n")
    return 0


def _retain_rust_notices(args, *, root):
    from . import cargo_tools
    from .cargo import _notice_environment
    from .native_plan import product_options, select_product

    root, products = product_options(root)
    product = select_product(products, args.product)
    arguments = ["retain", product.get("notice_directory", "ThirdParty"), args.source.absolute()]
    return cargo_tools.run(
        root, "rust-runtime", arguments, env=_notice_environment(os.environ, offline=False)
    ).returncode


def _prepare_macos_source(args, *, root):
    from .git_context import (
        INSPECTION_OPTIONS,
        checkout_status,
        inspection_environment,
        repository_environment,
    )
    from .macos_cache import CACHE_DIRECTORY_ENV, MacOSFrameworkCache
    from .macos_source import MacOSSourceCheckout
    from .manifest import macos_artifacts

    root = (args.root or root).resolve(strict=True)
    location = subprocess.check_output(
        ["git", *INSPECTION_OPTIONS, "rev-parse", "--show-toplevel"],
        cwd=root,
        env=inspection_environment(),
        text=True,
    ).rstrip("\r\n")
    if Path(location).resolve(strict=True) != root:
        raise ValueError("Select the SDK checkout root")

    def verify_source():
        return checkout_status(root, isolated=True) == (args.revision, False)

    if not verify_source():
        raise ValueError("macOS preparation requires a clean checkout at the specified revision")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", args.package):
        raise ValueError("Select a simple SDK package name")

    environment = repository_environment()
    products = [
        (artifact.bundle, artifact.receipt)
        for artifact in macos_artifacts(root, product=args.product)
    ]
    producer = MacOSSourceCheckout(root, environment=environment, product=args.product)
    cache = environment.get(CACHE_DIRECTORY_ENV)
    if not cache or not MacOSFrameworkCache(cache).prepare(
        producer, args.package, args.revision, products, verify_source=verify_source
    ):
        artifacts = root / "Artifacts"
        producer.ensure(
            available=all(
                (artifacts / bundle / "Info.plist").is_file() and (artifacts / receipt).is_file()
                for bundle, receipt in products
            )
        )
    if not verify_source():
        raise ValueError("SDK source changed during macOS preparation")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["quality"]:
        from .quality import run_quality

        return run_quality(Path.cwd(), argv[1:])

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
        c_headers,
        clean,
        distribution,
        registry_notices,
        sdk_checks,
        windows_rust_acceptance,
        xcframework_archive,
    )

    commands.add_parser(
        "quality", help="Check or format first-party source without building the product"
    )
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
        "prepare-macos-source",
        help="Prepare frameworks from a clean SDK checkout at a fixed revision",
    )
    command.add_argument("root", nargs="?", type=Path)
    command.add_argument("--package", required=True, help="SDK name used by the shared cache")
    command.add_argument("--revision", required=True, help="Exact SDK commit")
    command.add_argument("--product", help="Select a declared native product")
    command.set_defaults(handler=_prepare_macos_source)
    command = commands.add_parser(
        "xcframework-archive", help="Archive verified XCFrameworks and native build receipts"
    )
    command.add_argument("--output", type=Path, required=True, help="New directory outside the SDK")
    command.add_argument("--revision", help="Exact SDK commit; defaults to HEAD")
    command.set_defaults(handler=xcframework_archive.archive_command)
    c_headers.add_command(commands)
    distribution.add_command(commands)
    registry_notices.add_command(commands)
    sdk_checks.add_command(commands)
    commands.add_parser(
        "windows",
        help="Run declared Windows x64 acceptance or an SDK-owned fixture",
        usage="sdk-tooling windows {accept | SCRIPT [ARGS ...]}",
    )
    command = commands.add_parser(
        "windows-rust", help="Run declared Rust SDK acceptance on Windows x64"
    )
    command.add_argument("--desktop", action="store_true", help="Run the optional owned fixture")
    command.add_argument(
        "--packaged-desktop", action="store_true", help="Run the optional MSIX fixture"
    )
    command.add_argument(
        "--workspace-only",
        action="store_true",
        help="Check a captured workspace without the independent Git consumer",
    )
    command.set_defaults(handler=windows_rust_acceptance.accept_command)
    commands.add_parser("python", help="Run an SDK-owned Python fixture or -m module")
    args = parser.parse_args(argv)
    if handler := getattr(args, "handler", None):
        return handler(args, root=Path.cwd()) or 0
    parser.error("Specify an SDK Python script or -m module")


if __name__ == "__main__":
    sys.exit(main())
