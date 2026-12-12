"""Generate C declarations and Swift module maps from SDK-owned Rust ABI sources."""

import os
import re
import subprocess
import tomllib
from contextlib import ExitStack
from functools import cache, partial

from . import quality
from .artifacts import build_lock, stage_file
from .native_plan import product_options, select_product
from .workspaces import temporary_workspace


def _ordinary_path(path, *, allow_missing=False):
    if (
        path.resolve() != path
        or (not path.is_file() and (path.exists() or not allow_missing))
        or any(parent.exists() and not parent.is_dir() for parent in path.parents)
    ):
        raise ValueError(f"C header generation requires an ordinary file: {path}")
    return path


def _package(ffi):
    manifest = tomllib.loads(_ordinary_path(ffi / "Cargo.toml").read_text(encoding="utf-8"))
    package = manifest["package"]
    settings = package.get("metadata", {}).get("c-bindings", {})
    if (
        not isinstance(settings, dict)
        or set(settings) - {"module", "umbrella", "generated"}
        or any(
            not isinstance(settings.get(flag, False), bool) for flag in ("umbrella", "generated")
        )
    ):
        raise ValueError(f"Invalid Cargo package.metadata.c-bindings in {ffi}")
    return package["name"], settings


def _selected_packages(root, product, *, generated_only=False):
    root, products = product_options(root, required=not generated_only)
    if not products:
        return root, []
    selected = [select_product(products, product)] if product is not None else products.values()
    packages = []
    for options in selected:
        ffi = root / options.get("ffi", "crates/ffi")
        package, settings = _package(ffi)
        if not generated_only or settings.get("generated", False):
            packages.append((ffi, package, settings, options["symbol_prefix"]))
    return root, packages


def has_generated_products(root):
    """Whether the SDK opted into build-time C header generation."""
    return bool(_selected_packages(root, None, generated_only=True)[1])


def _bundled_framework(root, module):
    return (
        root
        / "Artifacts"
        / (module + ".xcframework")
        / "macos-arm64_x86_64"
        / (module + ".framework")
    )


def bundled_macos_declarations(root, framework):
    """Map generated checkout paths to their declared copies in one framework."""
    root, packages = _selected_packages(root, None, generated_only=True)
    module = framework.stem
    if framework != _bundled_framework(root, module):
        return {}
    matches = [
        (ffi, prefix) for ffi, _, settings, prefix in packages if settings.get("module") == module
    ]
    if len(matches) != 1:
        return {}
    ffi, prefix = matches[0]
    header = prefix.removesuffix("_") + ".h"
    retained = framework / "Versions/A"
    return {
        ffi / "include" / header: retained / "Headers" / header,
        ffi / "module.modulemap": retained / "Modules/module.modulemap",
    }


def _render_header(executable, config, source, package, *, process, dependency_metadata):
    config = _ordinary_path(config)
    _ordinary_path(source)
    settings = tomllib.loads(config.read_text(encoding="utf-8"))
    command = [executable, "--config", str(config)]
    if settings.get("parse", {}).get("parse_deps", False):
        if source.name != "lib.rs":
            raise ValueError(f"Dependency parsing requires the crate entry point: {config}")
        target = None
        if settings.get("only_target_dependencies", False) is True:
            target = process.get("env", os.environ).get("TARGET", "host-tuple")
        command.extend(("--crate", package, "--metadata", str(dependency_metadata(target))))
    else:
        command.append(str(source))
    relative_config = config.relative_to(process["cwd"])
    try:
        raw = subprocess.check_output(command, **process)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"cbindgen failed for {relative_config}") from error
    data = raw.decode("utf-8").replace("\r\n", "\n")
    if not data.strip() or not data.endswith("\n") or "\r" in data or "\0" in data:
        raise ValueError(f"cbindgen returned invalid header text for {relative_config}")
    return data.encode("utf-8")


def _render(root, packages, executable=None, env=None):
    outputs = {}
    retained = {}
    generated = {}
    process = {"cwd": root}
    if env is not None:
        process["env"] = env
    with ExitStack() as workspace:

        @cache
        def dependency_metadata(target):
            stage = workspace.enter_context(temporary_workspace(None, prefix="sdk-cbindgen-"))
            metadata = stage / "metadata.json"
            command = ["cargo", "metadata", "--locked", "--all-features", "--format-version", "1"]
            if target is not None:
                command.extend(("--filter-platform", target))
            try:
                with metadata.open("xb") as output:
                    subprocess.run(command, stdout=output, check=True, **process)
            except subprocess.CalledProcessError as error:
                raise RuntimeError(
                    "Could not resolve locked Cargo metadata for cbindgen"
                ) from error
            return metadata

        render_header = partial(
            _render_header, executable, process=process, dependency_metadata=dependency_metadata
        )
        for ffi, package, settings, prefix in packages:
            module = settings.get("module")
            if not isinstance(module, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", module):
                raise ValueError(
                    f"Declare a Swift module name in {ffi}/Cargo.toml package.metadata.c-bindings"
                )
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", prefix) or not prefix.removesuffix("_"):
                raise ValueError(f"Invalid C symbol prefix: {prefix}")
            module_map = ffi / "module.modulemap"
            if module_map in outputs:
                raise ValueError(f"C header generation requires distinct FFI crates: {ffi}")
            name = prefix.removesuffix("_") + ".h"
            keyword = "umbrella header" if settings.get("umbrella", True) else "header"
            files = {
                module_map: f'framework module {module} {{\n  {keyword} "{name}"\n  export *\n}}\n'.encode(),
            }
            if executable is None:
                outputs.update(files)
                continue
            header = ffi / "include" / name
            files[header] = render_header(ffi / "cbindgen.toml", ffi / "src/lib.rs", package)
            windows = ffi / "cbindgen-windows.toml"
            if windows.exists() or windows.is_symlink():
                files[ffi / "include/windows" / (prefix + "windows.h")] = render_header(
                    windows, ffi / "src/windows.rs", package
                )
            outputs.update(files)
            if settings.get("generated", False):
                framework = _bundled_framework(root, module) / "Versions/A"
                retained[framework / "Modules/module.modulemap"] = files[module_map]
                retained[framework / "Headers" / name] = files[header]
                generated.update(files)
            else:
                retained.update(files)
    return outputs, retained, generated


def _different(outputs):
    return [
        path
        for path, data in outputs.items()
        if not _ordinary_path(path, allow_missing=True).is_file() or path.read_bytes() != data
    ]


def _publish(root, outputs):
    if not _different(outputs):
        return
    build = root / ".native-build"
    if build.is_symlink():
        raise ValueError("Native build directory must not be a symlink")
    with (
        build_lock(build / "c-headers"),
        temporary_workspace(None, prefix="sdk-c-headers-") as stage,
    ):
        for index, path in enumerate(_different(outputs)):
            source = stage / str(index)
            source.write_bytes(outputs[path])
            stage_file(source, path)


def _verify_retained(root, retained):
    if changed := _different(retained):
        names = ", ".join(path.relative_to(root).as_posix() for path in changed)
        raise ValueError(
            f"Generated C headers or module maps differ: {names}. "
            "Run sdk-tooling c-headers generate or rebuild the affected XCFramework."
        )


def prepare_generated(root, *, env=None, product=None, verify=False):
    """Generate opted-in declarations, optionally verifying the bundled copies first."""
    root, packages = _selected_packages(root, product, generated_only=True)
    if packages:
        executable = quality.tool(root, "cbindgen", "cargo:cbindgen", env=env)
        outputs, retained, _ = _render(root, packages, executable, env)
        if verify:
            _verify_retained(root, retained)
        _publish(root, outputs)


def prepare_module_maps(root):
    """Stage generated module names for archive planning without rendering headers."""
    root, packages = _selected_packages(root, None, generated_only=True)
    outputs, _, _ = _render(root, packages)
    _publish(root, outputs)


def run_operation(args, *, root):
    root, packages = _selected_packages(root, args.product or None)
    executable = quality.tool(root, "cbindgen", "cargo:cbindgen")
    outputs, retained, generated = _render(root, packages, executable)
    if args.operation == "generate":
        _publish(root, outputs)
        return
    _verify_retained(root, retained)
    _publish(root, generated)


def add_command(commands):
    command = commands.add_parser("c-headers", help="Generate or verify C headers and module maps")
    command.add_argument("operation", choices=["check", "generate"])
    command.add_argument("--product", help="Select a declared native product")
    command.set_defaults(handler=run_operation)
