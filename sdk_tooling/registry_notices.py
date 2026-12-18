"""Capture selected registry source and notice inputs with the Rust helper."""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from . import cargo_tools
from .registry_sources import PackageIdentity

PackageKey = tuple[str, str, str, str]


@dataclass(frozen=True)
class RegistrySource:
    checksum: str
    inputs: dict[str, str]


@dataclass(frozen=True)
class GitSource:
    checkout: Path
    inputs: dict[str, str]


@dataclass(frozen=True)
class RegistrySnapshot:
    lock_digest: str
    sources: dict[PackageKey, RegistrySource]
    files: dict[str, bytes]
    retained: dict[str, bytes]
    cache_ids: dict[PackageKey, str]
    locked_packages: frozenset[PackageIdentity]
    workspace_inputs: dict[str, str]
    workspace_packages: dict[str, dict[str, str]]
    git_sources: dict[PackageKey, GitSource] = field(default_factory=dict)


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


def snapshot(graph, *, env, notice_graph=None, notice_directory=None):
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

    locked = tuple(graph.lock_only_packages())
    result = cargo_tools.run(
        graph.root,
        "cargo-registry",
        arguments,
        env=env,
        input=json.dumps(
            {
                "sources": graph.registry_packages(),
                "notices": notices,
                "workspace": list(graph.workspace_input_requests()),
                "git": list(graph.git_input_requests()),
                "locked": [
                    {"name": name, "version": version, "source": source}
                    for name, version, source in locked
                ],
            }
        ).encode(),
        capture_output=True,
    )
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(message or "Cargo registry verification failed")
    captured = json.loads(result.stdout)
    sources, cache_ids = {}, {}
    for record in captured["packages"]:
        key = package_key(record["package"])
        cache_ids[key] = record["cache_id"]
        if (inputs := record["inputs"]) is not None:
            sources[key] = RegistrySource(record["checksum"], inputs)
    git_sources = {}
    for record in captured.get("git", ()):
        key = package_key(record["package"])
        cache_ids[key] = record["cache_id"]
        git_sources[key] = GitSource(Path(record["checkout"]), record["inputs"])
    return RegistrySnapshot(
        lock_digest=captured["lock_digest"],
        sources=sources,
        files={name: bytes.fromhex(data) for name, data in captured["files"].items()},
        retained={name: bytes.fromhex(data) for name, data in captured["retained"].items()},
        cache_ids=cache_ids,
        locked_packages=frozenset(locked),
        workspace_inputs=captured["workspace"]["inputs"],
        workspace_packages=captured["workspace"]["packages"],
        git_sources=git_sources,
    )
