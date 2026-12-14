"""Invoke standalone Rust tools used to check native build evidence."""

import hashlib
import subprocess
from contextlib import contextmanager
from pathlib import Path


def compile_arguments(executable, *, rustc="rustc", target=None, linker=None):
    """Compile a standalone Rust tool from source bytes supplied on stdin."""
    command = [rustc, "--edition=2024", "--crate-name", executable.stem.replace("-", "_")]
    if target:
        command += ["--target", target, "-Ctarget-feature=+crt-static"]
    if linker is not None:
        command.append(f"-Clinker={linker}")
    return [*command, "-o", executable, "-"]


def pe_inspection_request(executable, library, machine, expected_exports):
    """Build the PE inspector command and its NUL-terminated export request."""
    names = tuple(expected_exports)
    if any("\0" in name for name in names):
        raise ValueError("DLL exports differ from the public C header")
    request = b"".join(name.encode() + b"\0" for name in names)
    return [executable, Path(library).absolute(), f"{machine:x}"], request


@contextmanager
def compiled_tool(source, executable, *, label, cwd, env, rustc="rustc", target=None, digest=None):
    """Compile an ordinary source file from its checked bytes, without a Cargo workspace."""
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"{label} must be an ordinary source file")
    contents = source.read_bytes()
    if digest is not None and hashlib.sha256(contents).hexdigest() != digest:
        raise ValueError(f"{label} differs from its build input")
    subprocess.run(
        compile_arguments(executable, rustc=rustc, target=target),
        input=contents,
        cwd=cwd,
        env=env,
        check=True,
        timeout=120,
    )
    yield
    if source.is_symlink() or source.read_bytes() != contents:
        raise ValueError(f"{label} source changed during inspection")
