"""Render and read declarations from C headers shared by native producers."""

import re
import subprocess
from pathlib import Path

_C_NON_CODE = re.compile(
    r"(?P<comment>/\*.*?\*/|//[^\r\n]*)|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'",
    re.DOTALL,
)


def _code(header, *, keep_literals=False):
    def replace(token):
        if keep_literals and token.lastgroup != "comment":
            return token[0]
        return re.sub(r"[^\r\n]+", " ", token[0])

    return _C_NON_CODE.sub(replace, header.decode("utf-8"))


def function_names(header: bytes, prefix: str) -> set[str]:
    """Find generated function names with a nonempty suffix after the given prefix."""
    if not re.fullmatch(r"[A-Za-z_]\w*", prefix, flags=re.ASCII):
        raise ValueError("A C identifier prefix is required")
    return set(re.findall(rf"\b({re.escape(prefix)}\w+)\s*\(", _code(header), flags=re.ASCII))


def abi_version(header: bytes, macro: str) -> int:
    """Read one ABI version macro whose value is a positive uint32 literal."""
    values = re.findall(
        rf"^[ \t]*#[ \t]*define[ \t]+{re.escape(macro)}\b([^\r\n]*)",
        _code(header, keep_literals=True),
        flags=re.MULTILINE | re.ASCII,
    )
    if len(values) == 1 and (
        literal := re.fullmatch(r"[ \t]+([1-9][0-9]{0,9})[uU]?[ \t]*", values[0])
    ):
        version = int(literal[1])
        if version <= 0xFFFF_FFFF:
            return version
    raise ValueError(f"Declare one positive uint32 ABI version in {macro}")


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
