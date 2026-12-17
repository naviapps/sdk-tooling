"""Generate C declarations and Swift module maps from SDK-owned Rust ABI sources."""

import json
import sys
from pathlib import Path

from . import c_abi, cargo_tools, quality
from .manifest import DEFAULT_FFI, macos_module, product_options
from .manifest import c_bindings as _package
from .native_plan import select_product


def generated_declarations(root, product=None, *, required=False):
    """Select products that generate their C headers and module maps from Rust."""
    root, products = product_options(root, required=required or product is not None)
    selected = [select_product(products, product)] if product is not None else products.values()
    packages = []
    for options in selected:
        ffi = root / options.get("ffi", DEFAULT_FFI)
        package, settings = _package(ffi)
        if settings.get("generated") is not True:
            raise ValueError(f"Declare generated = true for the C bindings in {ffi}/Cargo.toml")
        bindings = c_abi.GeneratedBindings(
            ffi,
            macos_module(ffi, settings),
            options["symbol_prefix"],
            umbrella=settings.get("umbrella", True),
        )
        packages.append((package, bindings))
    return root, packages


def _run_generator(root, packages, executable, *, env, verify):
    products = [
        {
            "package": package,
            "ffi": bindings.ffi.relative_to(root).as_posix(),
            "module": bindings.module,
            "prefix": bindings.symbol_prefix,
            "umbrella": bindings.umbrella,
        }
        for package, bindings in packages
    ]
    arguments = ["stage", "--root", root, "--cbindgen", Path(executable).absolute()]
    if verify:
        arguments.append("--verify")
    result = cargo_tools.run(
        root,
        "c-declarations",
        arguments,
        env=env,
        input=json.dumps(products).encode(),
        capture_output=True,
    )
    message = result.stderr.decode(errors="replace").strip()
    if result.returncode:
        raise ValueError(message or "C declaration generation failed")
    if message:
        print(message, file=sys.stderr)


def prepare_generated(root, *, env=None, product=None, verify=False, required=False):
    """Generate native declarations, optionally verifying the bundled copies first."""
    root, packages = generated_declarations(root, product, required=required)
    if packages:
        executable = quality.tool(root, "cbindgen", "cargo:cbindgen", env=env)
        _run_generator(root, packages, executable, env=env, verify=verify)


def run_operation(args, *, root):
    prepare_generated(root, product=args.product, verify=args.operation == "check", required=True)


def add_command(commands):
    command = commands.add_parser("c-headers", help="Generate or verify C headers and module maps")
    command.add_argument("operation", choices=["check", "generate"])
    command.add_argument("--product", help="Select a declared native product")
    command.set_defaults(handler=run_operation)
