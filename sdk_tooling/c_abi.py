"""Generate C headers and module maps for native producers."""

import re
import subprocess
from pathlib import Path


class GeneratedBindings:
    """Resolve the files produced by a native product's C binding declaration."""

    def __init__(self, ffi, module, prefix, *, umbrella):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", prefix) or not prefix.removesuffix("_"):
            raise ValueError(f"Invalid C symbol prefix: {prefix}")
        self.ffi = ffi
        self.module = module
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


def render_header(executable, config, source, *, cwd, env=None, crate=None, metadata=None) -> bytes:
    """Run cbindgen against one source file or a named crate with prepared metadata."""
    cwd = Path(cwd).absolute()
    config = cwd / config
    command = [executable, "--config", str(config)]
    if (crate is None) != (metadata is None):
        raise ValueError("C header generation requires both a crate and Cargo metadata")
    if crate is None:
        command.append(str(cwd / source))
    else:
        command.extend(("--crate", crate, "--metadata", str(cwd / metadata)))
    relative_config = config.relative_to(cwd)
    options = {} if env is None else {"env": env}
    try:
        raw = subprocess.check_output(command, cwd=cwd, **options)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"cbindgen failed for {relative_config}") from error
    data = raw.replace(b"\r\n", b"\n")
    if (
        not data.decode("utf-8").strip()
        or not data.endswith(b"\n")
        or b"\r" in data
        or b"\0" in data
    ):
        raise ValueError(f"cbindgen returned invalid header text for {relative_config}")
    return data
