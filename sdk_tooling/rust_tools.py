"""Compile the standalone Rust tools used to check Cargo evidence."""

import hashlib
import subprocess
from contextlib import contextmanager


@contextmanager
def compiled_tool(source, executable, *, label, cwd, env, rustc="rustc", target=None, digest=None):
    """Compile an ordinary source file from its checked bytes, without a Cargo workspace."""
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"{label} must be an ordinary source file")
    contents = source.read_bytes()
    if digest is not None and hashlib.sha256(contents).hexdigest() != digest:
        raise ValueError(f"{label} differs from its build input")
    command = [rustc, "--edition=2024", "--crate-name", executable.stem.replace("-", "_")]
    if target:
        command += ["--target", target, "-Ctarget-feature=+crt-static"]
    subprocess.run(
        [*command, "-o", executable, "-"],
        input=contents,
        cwd=cwd,
        env=env,
        check=True,
        timeout=120,
    )
    yield
    if source.is_symlink() or source.read_bytes() != contents:
        raise ValueError(f"{label} source changed during inspection")
