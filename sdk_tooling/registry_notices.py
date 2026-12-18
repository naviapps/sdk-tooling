"""Resolve the selected graph and verify original notices with the Rust helper."""

import json
import os

from . import cargo_tools
from .cargo import CargoDependencies, _source, source_environment


def add_command(commands):
    command = commands.add_parser(
        "registry-notices", help="Verify the original notices for the selected Cargo dependencies"
    )
    command.add_argument("--package", action="append", required=True, help="Workspace package name")
    command.add_argument("--target", action="append", required=True, help="Rust target triple")
    command.set_defaults(handler=_verify)


def _verify(args, *, root):
    dependencies = CargoDependencies(root, args.package, args.target, os.environ)
    packages = [
        {
            "name": package["name"],
            "version": package["version"],
            "source": _source(source),
            "manifest_path": package["manifest_path"],
        }
        for package in dependencies.packages
        if (source := package.get("source")) and source.startswith(("registry+", "sparse+"))
    ]
    return cargo_tools.run(
        dependencies.root,
        "cargo-registry",
        [],
        env=source_environment(os.environ),
        input=json.dumps(packages).encode(),
    ).returncode
