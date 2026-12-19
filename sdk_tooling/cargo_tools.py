"""Run locked Rust development commands from the checkout or packaged sources."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

from .artifacts import canonical_relative, file_sha256, files
from .cargo_build import compiler_artifacts

FFI_INPUT_CATALOG = "crates/cargo-registry/src/ffi-inputs.json"


def source_root(*, package=None):
    package = Path(__file__).resolve().parent if package is None else package.resolve()
    bundled = package / "rust-source"
    return bundled if bundled.is_dir() else package.parent


def manifest_path(crate, *, package=None):
    return source_root(package=package) / "crates" / crate / "Cargo.toml"


def ffi_helper_inputs(*, package=None):
    """Capture Rust helper inputs without starting Cargo or a verifier."""
    root = source_root(package=package)
    catalog = _ordinary_input(root / FFI_INPUT_CATALOG).read_bytes()
    inputs = json.loads(catalog)
    if inputs.keys() != {"files", "registry", "declarations", "aliases"}:
        raise ValueError("Invalid Rust helper input catalog")

    def selected(name):
        relative = canonical_relative(name)
        if (
            relative is None
            or ":" in name
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
        ):
            raise ValueError(f"Invalid Rust helper input path: {name}")
        return root / relative

    declarations = selected(inputs["declarations"])
    declaration_sources = {
        path
        for path in declarations.rglob("*.rs")
        if "tests" not in path.relative_to(declarations).parts and path.name != "tests.rs"
    }
    if not declaration_sources:
        raise ValueError("Rust helper source is missing for c-declarations")

    runtime = root / "crates/rust-runtime"
    bundle_package = root / "sdk_tooling"
    required = {name: selected(name) for name in inputs["files"]}
    sources = {
        *required.values(),
        *files(selected(inputs["registry"])),
        *declaration_sources,
        runtime / "Cargo.toml",
        runtime / "src/lib.rs",
        runtime / "src/main.rs",
        *files(runtime / "src"),
    }
    sources.discard(root / FFI_INPUT_CATALOG)
    result = {
        path.relative_to(root).as_posix(): file_sha256(_ordinary_input(path))
        for path in sorted(sources)
    }
    result[FFI_INPUT_CATALOG] = hashlib.sha256(catalog).hexdigest()
    for alias, original in inputs["aliases"].items():
        selected(alias)
        if alias in result or original not in required:
            raise ValueError(f"Invalid Rust helper input alias: {alias}")
        result[alias] = result[original]
    result.update(
        (path.relative_to(bundle_package).as_posix(), file_sha256(_ordinary_input(path)))
        for path in files(bundle_package / "rust-notices")
    )
    return result


def _ordinary_input(path):
    if not path.is_file() or path.resolve(strict=True) != path:
        raise ValueError(f"Rust helper requires ordinary input files: {path}")
    return path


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


def build_executable(root, crate, binary, *, env, target="host-tuple", target_dir=None, **process):
    """Build a locked host tool once and return its executable for direct requests."""
    command = _command(root, crate, "build", env=env, target=target, target_dir=target_dir)
    command.extend(("--bin", binary, "--message-format=json"))
    paths = [
        Path(message["executable"])
        for message in compiler_artifacts(command, root=root, env=env, **process)
        if message["target"]["name"] == binary and message["executable"]
    ]
    if len(paths) != 1 or not paths[0].is_absolute() or not paths[0].is_file():
        raise ValueError(f"Cargo did not produce one SDK Tooling executable for {binary}")
    return paths[0]
