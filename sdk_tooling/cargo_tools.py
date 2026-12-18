"""Run locked Rust development commands from the checkout or packaged sources."""

import json
import os
import shutil
import subprocess
from pathlib import Path

from .artifacts import file_sha256, files


def source_root(*, package=None):
    package = Path(__file__).resolve().parent if package is None else package.resolve()
    bundled = package / "rust-source"
    return bundled if bundled.is_dir() else package.parent


def manifest_path(crate, *, package=None):
    return source_root(package=package) / "crates" / crate / "Cargo.toml"


def c_declaration_inputs(*, package=None):
    """Use identical receipt keys for source checkouts and installed tools."""
    manifest = manifest_path("c-declarations", package=package)
    directory = manifest.parent
    root = directory.parent.parent
    sources = [
        path
        for path in sorted((directory / "src").rglob("*.rs"))
        if "tests" not in path.relative_to(directory).parts and path.name != "tests.rs"
    ]
    if not sources:
        raise ValueError("Rust helper source is missing for c-declarations")
    inputs = [
        ("crates/c-declarations/Cargo.lock", root / "Cargo.lock"),
        *((path.relative_to(root).as_posix(), path) for path in (manifest, *sources)),
        ("crates/pinned_tools.rs", root / "crates/pinned_tools.rs"),
    ]
    return _ordinary_input_hashes(inputs)


def registry_inputs(*, package=None):
    """Hash the locked Rust inputs used to verify registry sources and notices."""
    root = source_root(package=package)
    directory = root / "crates/cargo-registry"
    sources = {
        root / "Cargo.toml",
        root / "Cargo.lock",
        root / "rust-toolchain.toml",
        root / "crates/c_header.rs",
        root / "crates/pe_header.rs",
        root / "crates/windows-pe/Cargo.toml",
        root / "crates/windows-pe/src/lib.rs",
        directory / "Cargo.toml",
        directory / "src/lib.rs",
        directory / "src/main.rs",
        *files(directory / "src"),
    }
    return _ordinary_input_hashes(
        (path.relative_to(root).as_posix(), path) for path in sorted(sources)
    )


def runtime_notice_inputs(*, package=None):
    """Hash the Rust inputs and the catalog actually included in the helper."""
    root = source_root(package=package)
    runtime = root / "crates/rust-runtime"
    bundle_package = root / "sdk_tooling"
    sources = {
        root / "Cargo.toml",
        root / "Cargo.lock",
        runtime / "Cargo.toml",
        runtime / "src/lib.rs",
        runtime / "src/main.rs",
        *files(runtime / "src"),
    }
    inputs = [
        *((path.relative_to(root).as_posix(), path) for path in sorted(sources)),
        *(
            (path.relative_to(bundle_package).as_posix(), path)
            for path in files(bundle_package / "rust-notices")
        ),
    ]
    return _ordinary_input_hashes(inputs)


def _ordinary_input_hashes(inputs):
    result = {}
    for name, path in inputs:
        if not path.is_file() or path.resolve(strict=True) != path:
            raise ValueError(f"Rust helper requires ordinary input files: {path}")
        result[name] = file_sha256(path)
    return result


def _command(root, crate, command, *, env, target, target_dir):
    cargo = shutil.which("cargo", path=env.get("PATH"))
    if cargo is None:
        raise ValueError("Put the SDK's pinned Cargo on PATH")
    return [
        Path(cargo).absolute(),
        command,
        "--quiet",
        "--locked",
        *(("--target", target) if target is not None else ()),
        "--target-dir",
        root / "target" / "sdk-tooling" if target_dir is None else target_dir,
        "--manifest-path",
        manifest_path(crate),
    ]


def run(root, crate, arguments, *, env=None, target="host-tuple", target_dir=None, **process):
    environment = os.environ if env is None else env
    command = _command(root, crate, "run", env=environment, target=target, target_dir=target_dir)
    return subprocess.run([*command, "--", *arguments], cwd=root, env=environment, **process)


def build_executable(root, crate, binary, *, env, target="host-tuple", target_dir=None):
    """Build a locked host tool once and return its executable for direct requests."""
    command = _command(root, crate, "build", env=env, target=target, target_dir=target_dir)
    result = subprocess.run(
        [*command, "--bin", binary, "--message-format=json"],
        cwd=root,
        env=env,
        capture_output=True,
    )
    if result.returncode:
        raise RuntimeError(f"Could not build the SDK Tooling helper {binary}")
    paths = []
    for line in result.stdout.splitlines():
        message = json.loads(line)
        if (
            message.get("reason") == "compiler-artifact"
            and message["target"]["name"] == binary
            and message["executable"]
        ):
            paths.append(Path(message["executable"]))
    if len(paths) != 1 or not paths[0].is_absolute() or not paths[0].is_file():
        raise ValueError(f"Cargo did not produce one SDK Tooling executable for {binary}")
    return paths[0]
