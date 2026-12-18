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
    from .cargo import _graph_request, _graph_selection, _notice_environment

    root = Path(root).resolve()
    selection = _graph_selection(args.package, args.target)
    request = _graph_request(root, os.environ, [selection])
    return cargo_tools.run(
        root,
        "cargo-registry",
        ["verify-selected-notices"],
        env=_notice_environment(os.environ, offline=False),
        input=json.dumps(request).encode(),
    ).returncode


def run_capture(root, arguments, request, *, env):
    result = cargo_tools.run(
        root,
        "cargo-registry",
        arguments,
        env=env,
        input=json.dumps(request).encode(),
        capture_output=True,
    )
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(message or "Cargo registry verification failed")
    return json.loads(result.stdout)


def decode_snapshot(captured, selection_digest):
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
