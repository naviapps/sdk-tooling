"""Capture selected registry source and notice inputs with the Rust helper."""

import json
import os
from dataclasses import dataclass
from pathlib import Path

from . import cargo_tools

PackageKey = tuple[str, str, str, str]


@dataclass(frozen=True)
class RegistrySnapshot:
    lock_digest: str
    selection_digest: str
    provenance: dict
    remaps: tuple[tuple[Path, str], ...]
    files: dict[str, bytes]
    retained: dict[str, bytes]
    cache_ids: dict[PackageKey, str]
    script_roots: tuple[str, ...] = ()


def package_key(package) -> PackageKey:
    return package["name"], package["version"], package["source"], package["manifest_path"]


def add_command(commands):
    command = commands.add_parser(
        "registry-notices", help="Verify the original notices for the selected Cargo dependencies"
    )
    command.add_argument("--package", action="append", required=True, help="Workspace package name")
    command.add_argument("--target", action="append", required=True, help="Rust target triple")
    command.set_defaults(handler=_verify)


def _verify(args, *, root):
    from .cargo import CargoDependencies, _notice_environment

    dependencies = CargoDependencies(root, args.package, args.target, os.environ)
    return cargo_tools.run(
        dependencies.root,
        "cargo-registry",
        [],
        env=_notice_environment(os.environ, offline=False),
        input=json.dumps(dependencies.registry_packages()).encode(),
    ).returncode


def snapshot(graph, *, env, notice_graph=None, notice_directory=None, script_roots=False):
    """Verify each selected cache entry once and return the requested inputs."""
    if (notice_graph is None) != (notice_directory is None):
        raise ValueError("Select both a registry notice graph and its notice directory")
    arguments = ["snapshot-graphs"]
    notices = None
    if notice_graph is not None:
        if notice_graph.root != graph.root:
            raise ValueError("Registry source and notice graphs must share a workspace")
        arguments.append(notice_directory)
        notices = notice_graph.registry_packages()

    selection = graph.snapshot_selection()
    selection_digest = graph.selection_digest()
    result = cargo_tools.run(
        graph.root,
        "cargo-registry",
        arguments,
        env=env,
        input=json.dumps(
            {"graph": selection, "notices": notices, "script_roots": script_roots}
        ).encode(),
        capture_output=True,
    )
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(message or "Cargo registry verification failed")
    captured = json.loads(result.stdout)
    return RegistrySnapshot(
        lock_digest=captured["lock_digest"],
        selection_digest=selection_digest,
        provenance=captured["provenance"],
        remaps=tuple((Path(path), label) for path, label in captured["remaps"]),
        files={name: bytes.fromhex(data) for name, data in captured["files"].items()},
        retained={name: bytes.fromhex(data) for name, data in captured["retained"].items()},
        cache_ids={package_key(row["package"]): row["cache_id"] for row in captured["cache_ids"]},
        script_roots=tuple(captured["script_roots"]),
    )
