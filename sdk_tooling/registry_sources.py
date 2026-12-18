"""Read locked Cargo metadata and inspect local Git sources offline."""

import json
import os
import subprocess
import tomllib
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


def locked_metadata_output(root, target, env):
    """Run Cargo's locked offline metadata command for an explicit target."""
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
    return offline_command(command, root, env, operation="Cargo metadata")


def locked_metadata(root, target, env):
    """Read Cargo metadata for local Git checkout discovery."""
    metadata = json.loads(locked_metadata_output(root, target, env))
    if Path(metadata["workspace_root"]).resolve() != Path(root).resolve():
        raise RuntimeError("Cargo resolved a different workspace root")
    return metadata
