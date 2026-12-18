"""Resolve locked Cargo inputs and inspect candidate sources offline."""

import json
import os
import subprocess
import tomllib
from functools import cache
from pathlib import Path

_GIT_INSPECTION_OPTIONS = (
    "-c",
    "core.hooksPath=" + os.devnull,
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.longpaths=true",
)


PackageIdentity = tuple[str, str, str | None]


def package_identity(package) -> PackageIdentity:
    return package["name"], package["version"], package.get("source")


def lock_index(data):
    """Index Cargo.lock identities and reject ambiguous entries on lookup."""
    records = {}
    for package in tomllib.loads(data.decode()).get("package", []):
        identity = package_identity(package)
        records[identity] = None if identity in records else package
    return records


def locked_package(records, package):
    record = records.get(package_identity(package))
    if record is None:
        raise RuntimeError("Selected dependency has no exact Cargo.lock identity")
    return record


def offline_command(arguments, root, env, *, operation, input_bytes=None):
    options = {"input": input_bytes} if input_bytes is not None else {}
    try:
        return subprocess.check_output(
            arguments, cwd=root, env=env, stderr=subprocess.PIPE, timeout=120, **options
        )
    except subprocess.TimeoutExpired:
        failure = "timed out"
    except subprocess.CalledProcessError as error:
        failure = f"exited with status {error.returncode}"
    except OSError:
        failure = "could not start or communicate with the subprocess"
    except subprocess.SubprocessError:
        failure = "subprocess failed"
    # Only the fixed operation label is safe to retain from this inspection.
    raise RuntimeError(
        f"Offline Cargo dependency inspection failed ({operation}): {failure}"
    ) from None


def inspection_runner(crate, env):
    """Create a local Git inspection command rooted at the selected crate."""
    environment = {key: value for key, value in env.items() if not key.upper().startswith("GIT_")}
    environment.update(
        GIT_ALLOW_PROTOCOL="",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
    )

    def git(operation, *arguments, **options):
        return offline_command(
            ["git", *_GIT_INSPECTION_OPTIONS, *arguments],
            crate,
            environment,
            operation=operation,
            **options,
        )

    return git


def locked_metadata(root, target, env, *, read=None):
    """Resolve an explicit target offline, using the caller's runner if supplied."""
    command = [
        "cargo",
        "metadata",
        "--locked",
        "--offline",
        "--format-version",
        "1",
        "--filter-platform",
        target,
    ]
    output = (
        offline_command(command, root, env, operation="Cargo metadata")
        if read is None
        else read(command)
    )
    metadata = json.loads(output)
    if Path(metadata["workspace_root"]).resolve() != Path(root).resolve():
        raise RuntimeError("Cargo resolved a different workspace root")
    return metadata


def cached_metadata(root, env):
    """Resolve one locked workspace graph per target in the current operation."""

    @cache
    def load(target):
        return locked_metadata(root, target, env)

    return load


def selected_packages(metadata, names):
    """Return selected descriptors, workspace members, and features from Cargo metadata."""
    packages = {package["id"]: package for package in metadata["packages"]}
    members = set(metadata["workspace_members"])
    nodes = {node["id"]: node for node in metadata["resolve"]["nodes"]}
    pending = []
    for name in names:
        roots = [
            identity
            for identity in metadata["workspace_members"]
            if packages[identity]["name"] == name
        ]
        if len(roots) != 1:
            raise ValueError("Missing unambiguous selected workspace package: " + name)
        pending.extend(roots)

    selected, features = {}, {}
    while pending:
        identity = pending.pop()
        if identity in selected:
            continue
        node = nodes[identity]
        selected[identity] = packages[identity]
        features[identity] = sorted(node.get("features", []))
        pending.extend(
            dependency["pkg"]
            for dependency in node["deps"]
            if any(kind["kind"] in (None, "build") for kind in dependency["dep_kinds"])
        )
    return selected, members.intersection(selected), features


def select_targets(metadata, names, targets):
    """Merge selected packages and track each target's selected features."""
    selected, workspace, features = {}, set(), {}
    for target in targets:
        packages, members, target_features = selected_packages(metadata(target), names)
        workspace.update(members)
        for identity, package in packages.items():
            if selected.setdefault(identity, package) != package:
                raise RuntimeError("Cargo package descriptor changed between targets")
            features.setdefault(identity, {})[target] = target_features[identity]
    return selected, workspace, features
