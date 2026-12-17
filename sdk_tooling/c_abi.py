"""Generate C headers and module maps for native producers."""

import re


class GeneratedBindings:
    """Resolve the files produced by a native product's C binding declaration."""

    def __init__(self, ffi, module, prefix, *, umbrella):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", prefix) or not prefix.removesuffix("_"):
            raise ValueError(f"Invalid C symbol prefix: {prefix}")
        self.ffi = ffi
        self.module = module
        self.symbol_prefix = prefix
        self.umbrella = umbrella
        self.module_map = ffi / "module.modulemap"
        self.header = ffi / "include" / (prefix.removesuffix("_") + ".h")
        self.module_map_contents = module_map(module, self.header.name, umbrella=umbrella)
        self.windows_config = ffi / "cbindgen-windows.toml"
        self.windows_header = (
            ffi / "include/windows" / (prefix + "windows.h")
            if self.windows_config.exists() or self.windows_config.is_symlink()
            else None
        )


def ordinary_file(path, *, allow_missing=False):
    if (
        path.is_symlink()
        or path.resolve() != path
        or (not path.is_file() and (path.exists() or not allow_missing))
        or any(parent.exists() and not parent.is_dir() for parent in path.parents)
    ):
        raise ValueError(f"C bindings require an ordinary file: {path}")
    return path


def module_map(module: str, header: str, *, umbrella: bool) -> bytes:
    """Render the framework's module declaration for one public header."""
    directive = "umbrella header" if umbrella else "header"
    return f'framework module {module} {{\n  {directive} "{header}"\n  export *\n}}\n'.encode(
        "utf-8"
    )
