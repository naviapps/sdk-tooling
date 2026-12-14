"""Invoke standalone Rust tools used to check native build evidence."""

import hashlib
import os
import subprocess
import tempfile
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


class _MacOSInspector:
    def __init__(self, run, source_sha256):
        self._run = run
        self._source_sha256 = source_sha256

    def __call__(
        self, library, *, minimum_macos, install_name, expected_exports, expected_sha256=None
    ):
        if expected_sha256 is not None and self._source_sha256 != expected_sha256:
            raise ValueError("Mach-O inspector source differs from the build receipt")
        names = tuple(expected_exports)
        if not names or any(not name or "\0" in name for name in names):
            raise ValueError("The framework requires distinct public exports")
        request = b"".join(name.encode() + b"\0" for name in names)
        result = self._run(
            Path(library).absolute(), minimum_macos, install_name, input_bytes=request
        )
        if result.returncode == 2 and result.stderr and not result.stdout:
            raise ValueError(result.stderr.decode("utf-8", errors="replace").strip())
        if result.returncode or result.stdout or result.stderr:
            raise ValueError("Unexpected response from the Mach-O inspector")

    def dependency_sources(self, paths, *, expected_sha256):
        if self._source_sha256 != expected_sha256:
            raise ValueError("The Rust dependency parser differs from its build input")
        result = self._run("--dep-info", *paths)
        if result.returncode == 2:
            raise ValueError(result.stderr.decode().strip())
        if result.returncode == 1 and result.stderr and not result.stdout:
            raise OSError(result.stderr.decode().strip())
        result.check_returncode()
        if result.stdout:
            yield from map(Path, result.stdout.decode().split("\n"))


@contextmanager
def macho_inspector(source, *, cwd=None, env=None):
    """Compile the macOS inspector once to read compiler inputs and native libraries."""
    with tempfile.TemporaryDirectory(prefix="sdk-macos-inspector-") as temporary:
        directory = Path(temporary).resolve()
        name = "sdk-macos-inspector.exe" if os.name == "nt" else "sdk-macos-inspector"
        executable = directory / name
        compiled_digest = None

        def executable_digest():
            if executable.is_symlink() or not executable.is_file():
                raise ValueError("Expected an ordinary Mach-O inspector executable")
            with executable.open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").digest()

        def run(*arguments, input_bytes=None):
            nonlocal compiled_digest
            if compiled_digest is None:
                subprocess.run(
                    compile_arguments(executable),
                    input=source,
                    cwd=cwd,
                    env=env,
                    check=True,
                    timeout=120,
                )
                compiled_digest = executable_digest()
            elif executable_digest() != compiled_digest:
                raise ValueError("The compiled Mach-O inspector changed during inspection")
            result = subprocess.run(
                [executable, *arguments],
                input=input_bytes,
                capture_output=True,
                cwd=cwd,
                env=env,
                timeout=120,
            )
            if executable_digest() != compiled_digest:
                raise ValueError("The compiled Mach-O inspector changed during inspection")
            return result

        yield _MacOSInspector(run, hashlib.sha256(source).hexdigest())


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
