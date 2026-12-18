"""Offline provenance and registry identities for selected Cargo FFI graphs.

Package properties expose Cargo descriptors for private build orchestration.
provenance() returns only portable identities and relative file hashes. Registry
notices and explicit maintainer Rust-runtime retention are separate operations.
Native builds read the library notice from the pinned compiler component.
"""

from __future__ import annotations

import hashlib
import json
import os
import tomllib
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path, PurePosixPath

from . import registry_notices
from .cargo_build import rustflags
from .git_context import repository_environment, source_url
from .registry_sources import (
    locked_metadata_output,
    run_git_inspection,
)

REGISTRY_NOTICE_INDEX = "registry-notices.json"
REGISTRY_UPSTREAM_INDEX = "registry-upstream-notices.json"
REGISTRY_UPSTREAM_DIRECTORY = "RegistryUpstream"


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _relative(name):
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or "\\" in name
        or any(":" in part or part in ("", ".") for part in path.parts)
    ):
        raise RuntimeError("Unsafe relative source or notice path")
    return path


def _open_source(path):
    if path.is_symlink() or not path.is_file():
        raise RuntimeError("Source or notice must be a regular file")
    return path.open("rb")


def _read(path):
    with _open_source(path) as source:
        return source.read()


def notice_root(root, relative="ThirdParty"):
    """Select a repository-owned notice tree without crossing links or boundaries."""
    root = Path(root).resolve()
    relative = _relative(str(relative))
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise RuntimeError("Notice directory must not contain a symlink")
    return current


def source_environment(environment):
    """Remove credentials and Git overrides from Cargo source inspection."""
    env = {
        key: value
        for key, value in environment.items()
        if not any(word in key.upper() for word in ("TOKEN", "PASSWORD", "SECRET"))
        and key not in ("SSH_AUTH_SOCK", "GIT_ASKPASS", "SSH_ASKPASS")
    }
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
    )
    return env


def _offline_environment(environment):
    return dict(source_environment(environment), CARGO_NET_OFFLINE="true")


def _notice_environment(env, *, offline):
    helper_env = dict(source_environment(env), RUSTUP_AUTO_INSTALL="0", CARGO_ENCODED_RUSTFLAGS="")
    if offline:
        helper_env["CARGO_NET_OFFLINE"] = "true"
    return helper_env


def git_package_identity(url, revision):
    return f"git+{url}?rev={revision}#{revision}"


def workspace_git_pins(root, names):
    """Read the selected Git dependency declarations from the workspace manifest."""
    if not names:
        return {}
    try:
        dependencies = tomllib.loads(_read(root / "Cargo.toml").decode("utf-8"))["workspace"][
            "dependencies"
        ]
        pins = {name: dependencies[name] for name in names}
    except (KeyError, TypeError):
        raise ValueError("Select Git packages declared in Cargo workspace.dependencies") from None
    if any(not isinstance(pin, dict) or not {"git", "rev"} <= pin.keys() for pin in pins.values()):
        raise ValueError("Workspace Git dependencies must declare their URL and revision")
    return pins


def locked_git_checkouts(
    root, dependencies, *, target="host-tuple", environment=None, target_dir=None
):
    """Locate exact Git packages using the producer's locked offline Cargo metadata."""
    if not dependencies:
        return {}
    root = Path(root).resolve(strict=True)
    env = repository_environment(environment)
    metadata_env = dict(_offline_environment(env), RUSTUP_AUTO_INSTALL="0")
    pins = {
        name: {"git": source_url(pin["git"]), "rev": pin["rev"]}
        for name, pin in dependencies.items()
    }
    metadata = locked_metadata_output(root, target, metadata_env).decode("utf-8")
    result = run_git_inspection(
        root,
        ["resolve-git-checkouts"],
        env=_notice_environment(env, offline=True),
        target=target if os.name == "nt" and target.endswith("-pc-windows-msvc") else "host-tuple",
        target_dir=target_dir,
        input_bytes=json.dumps({"metadata": metadata, "dependencies": pins}).encode(),
    )
    return {url: Path(path) for url, path in json.loads(result).items()}


def verify_inherited_notice_tree(
    root, revision, upstream, upstream_revision, directory, *, environment, target, target_dir
):
    """Check the producer's retained notice files against the pinned delivery."""
    run_git_inspection(
        root,
        ["verify-inherited-notice", revision, upstream, upstream_revision, directory],
        env=_notice_environment(repository_environment(environment), offline=True),
        target=target,
        target_dir=target_dir,
    )


def _graph_selection(packages, targets):
    if isinstance(packages, str) or isinstance(targets, str) or not packages or not targets:
        raise ValueError("Select package names and at least one target")
    return {"roots": list(packages), "targets": sorted(set(targets))}


def _graph_request(root, env, selections):
    offline_env = _offline_environment(env)
    targets = dict.fromkeys(target for selection in selections for target in selection["targets"])
    return {
        "metadata": {
            target: locked_metadata_output(root, target, offline_env).decode("utf-8")
            for target in targets
        },
        "selections": selections,
    }


class CargoDependencies:
    """Resolve and verify the selected targets' normal and build dependencies."""

    @classmethod
    def prepare_native(
        cls,
        root,
        env,
        packages,
        targets,
        *,
        notices=None,
        helper_env=None,
        offline=False,
        script_roots=False,
    ):
        """Capture the selected sources and optional (packages, targets, directory) notices."""
        root = Path(root).resolve()
        selections = [_graph_selection(packages, targets)]
        arguments = ["prepare-native"]
        if notices is not None:
            notice_packages, notice_targets, notice_directory = notices
            selections.append(_graph_selection(notice_packages, notice_targets))
            arguments.append(notice_directory)
        request = _graph_request(root, env, selections) | {"script_roots": script_roots}
        result = registry_notices.run_capture(
            root,
            arguments,
            request,
            env=_notice_environment(env if helper_env is None else helper_env, offline=offline),
        )
        graph = cls(root, packages, targets, env, _graph=result["graph"])
        return graph, registry_notices.decode_snapshot(result["snapshot"], graph.selection_digest())

    def __init__(
        self,
        root: Path,
        packages: Sequence[str],
        targets: Sequence[str],
        env: dict,
        *,
        helper_env=None,
        _graph=None,
    ):
        self.root = Path(root).resolve()
        self.env = _offline_environment(env)
        if _graph is None:
            selection = _graph_selection(packages, targets)
            (_graph,) = registry_notices.run_capture(
                self.root,
                ["select"],
                _graph_request(self.root, env, [selection]),
                env=_notice_environment(env if helper_env is None else helper_env, offline=False),
            )
        self._graph = _graph
        self.roots, self.targets = _graph["roots"], _graph["targets"]
        self.packages = _graph["packages"]
        self._workspace = set(_graph["workspace"])
        self.workspace_packages = [p for p in self.packages if p["id"] in self._workspace]
        self._features = _graph["features"]

    def packages_for_target(self, target):
        return (package for package in self.packages if target in self._features[package["id"]])

    def provenance(self, *, registry_snapshot=None):
        """Return {roots, targets, workspaceInputs, packages}; no local absolute paths."""
        return deepcopy(self._verified_snapshot(registry_snapshot).provenance)

    def _verified_snapshot(self, snapshot):
        if snapshot is None:
            snapshot = registry_notices.snapshot(
                self, env=_notice_environment(self.env, offline=True)
            )
        if _hash(_read(self.root / "Cargo.lock")) != snapshot.lock_digest:
            raise RuntimeError("Cargo.lock changed after registry verification")
        if self.selection_digest() != snapshot.selection_digest:
            raise RuntimeError("Cargo dependency selection changed after registry verification")
        return snapshot

    def selection_digest(self):
        return _hash(json.dumps(self._graph, sort_keys=True).encode())

    def configure_remaps(self, env, *, sysroot, registry_snapshot=None):
        """Set stable remaps from the same verified inputs returned as provenance."""
        flags = rustflags(env)
        sysroot = Path(sysroot)
        if not sysroot.is_absolute() or not sysroot.is_dir():
            raise RuntimeError("Compiler did not report an installed absolute sysroot")
        snapshot = self._verified_snapshot(registry_snapshot)
        remaps = set(snapshot.remaps)
        remaps.update(((self.root, "/workspace"), (sysroot, "/rust-toolchain")))
        for path, label in sorted(
            remaps, key=lambda item: (len(str(item[0])), str(item[0]), item[1])
        ):
            flag = "--remap-path-prefix=" + str(path) + "=" + label
            if flag not in flags:
                flags.append(flag)
        env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(flags)
        return deepcopy(snapshot.provenance)

    def registry_packages(self):
        """Return the selected registry descriptors for verification."""
        return [
            {
                "name": package["name"],
                "version": package["version"],
                "source": source,
                "manifest_path": package["manifest_path"],
            }
            for package in self.packages
            if (source := package.get("source")) and source.startswith(("registry+", "sparse+"))
        ]
