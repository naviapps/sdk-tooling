"""Run locked Rust development commands from the checkout or packaged sources."""

import os
import shutil
import subprocess
from pathlib import Path

from .artifacts import file_sha256


def source_root(*, package=None):
    package = Path(__file__).resolve().parent if package is None else package.resolve()
    bundled = package / "rust-source"
    return bundled if bundled.is_dir() else package.parent


def manifest_path(crate, *, package=None):
    return source_root(package=package) / "crates" / crate / "Cargo.toml"


def source_inputs(crate, *, package=None):
    """Use identical receipt keys for source checkouts and installed tools."""
    manifest = manifest_path(crate, package=package)
    directory = manifest.parent
    lock = directory.parent.parent / "Cargo.lock"
    sources = [
        path
        for path in sorted((directory / "src").rglob("*.rs"))
        if "tests" not in path.relative_to(directory).parts and path.name != "tests.rs"
    ]
    if not sources:
        raise ValueError(f"Rust helper source is missing for {crate}")
    inputs = [
        ("Cargo.toml", manifest),
        ("Cargo.lock", lock),
        *((path.relative_to(directory).as_posix(), path) for path in sources),
    ]
    result = {}
    for name, path in inputs:
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError(f"Rust helper requires ordinary input files: {path}")
        result[f"crates/{crate}/{name}"] = file_sha256(path)
    return result


def run(root, crate, arguments, *, env=None, **process):
    environment = os.environ if env is None else env
    cargo = shutil.which("cargo", path=environment.get("PATH"))
    if cargo is None:
        raise ValueError("Put the SDK's pinned Cargo on PATH")
    return subprocess.run(
        [
            Path(cargo).absolute(),
            "run",
            "--quiet",
            "--locked",
            "--target",
            "host-tuple",
            "--target-dir",
            root / "target" / "sdk-tooling",
            "--manifest-path",
            manifest_path(crate),
            "--",
            *arguments,
        ],
        cwd=root,
        env=environment,
        **process,
    )
