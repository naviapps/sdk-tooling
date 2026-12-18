"""Resolve the selected graph and verify original notices with the Rust helper."""

import json
import os

from . import cargo_tools
from .cargo import CargoDependencies, source_environment


def add_command(commands):
    command = commands.add_parser(
        "registry-notices", help="Verify the original notices for the selected Cargo dependencies"
    )
    command.add_argument("--package", action="append", required=True, help="Workspace package name")
    command.add_argument("--target", action="append", required=True, help="Rust target triple")
    command.set_defaults(handler=_verify)


def _verify(args, *, root):
    dependencies = CargoDependencies(root, args.package, args.target, os.environ)
    return cargo_tools.run(
        dependencies.root,
        "cargo-registry",
        [],
        env=source_environment(os.environ),
        input=json.dumps(dependencies.registry_packages()).encode(),
    ).returncode


def capture(dependencies, notice_directory, *, env, registry_inputs):
    """Read generated and retained notice files from the same Rust verification."""
    result = cargo_tools.run(
        dependencies.root,
        "cargo-registry",
        ["capture", notice_directory],
        env=env,
        input=json.dumps(dependencies.registry_packages(registry_inputs=registry_inputs)).encode(),
        capture_output=True,
    )
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(message or "Cargo registry notice verification failed")
    captured = json.loads(result.stdout)
    generated = {name: bytes.fromhex(data) for name, data in captured["files"].items()}
    retained = {name: bytes.fromhex(data) for name, data in captured["retained"].items()}
    return generated, retained
