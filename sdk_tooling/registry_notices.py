"""Capture selected registry source and notice inputs with the Rust helper."""

import json
import os
import shutil
import subprocess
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
    from .cargo import _graph_selection, _notice_environment, _offline_environment

    root = Path(root).resolve()
    selection = _graph_selection(args.package, args.target)
    return run_graph(
        root,
        ["verify-selected-notices"],
        {"selections": [selection]},
        env=_notice_environment(os.environ, offline=False),
        metadata_env=_offline_environment(os.environ),
    ).returncode


def run_graph(root, arguments, request, *, env, metadata_env, capture_output=False):
    search_path = os.pathsep.join(str(root / path) for path in os.get_exec_path(metadata_env))
    cargo = shutil.which("cargo", path=search_path)
    if cargo is None:
        raise RuntimeError(
            "Offline Cargo dependency inspection failed (Cargo metadata): "
            "could not start or communicate with the subprocess"
        )
    executable = cargo_tools.build_executable(root, "cargo-registry", "sdk-cargo-registry", env=env)
    # Cargo resolves the SDK's graph in its own build environment. The helper can
    # use different Rust flags and linking tools, such as native MSVC on ARM64.
    metadata = {
        "cargo": str(Path(cargo).absolute()),
        "set": {key: value for key, value in metadata_env.items() if env.get(key) != value},
        "remove": sorted(env.keys() - metadata_env.keys()),
    }
    return subprocess.run(
        [executable, *arguments],
        cwd=root,
        env=env,
        input=json.dumps(request | {"cargo_metadata": metadata}).encode(),
        capture_output=capture_output,
    )


def run_capture(root, arguments, request, *, env, metadata_env):
    result = run_graph(
        root, arguments, request, env=env, metadata_env=metadata_env, capture_output=True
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
