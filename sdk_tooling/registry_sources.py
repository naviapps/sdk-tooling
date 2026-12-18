"""Configure locked Cargo metadata and run the Rust Git source inspector."""

import os
import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path

from . import cargo_tools
from .workspaces import temporary_workspace

CARGO_METADATA_FAILURE = "Offline Cargo dependency inspection failed (Cargo metadata): "


def cargo_metadata_request(root, env, metadata_env):
    """Select Cargo and its build environment for one Rust inspection request."""
    search_path = os.pathsep.join(str(root / path) for path in os.get_exec_path(metadata_env))
    cargo = shutil.which("cargo", path=search_path)
    if cargo is None:
        raise RuntimeError(
            CARGO_METADATA_FAILURE + "could not start or communicate with the subprocess"
        )
    executable = {"cargo": str(Path(cargo).absolute())}
    if env is None:
        # Cargo run may already have adjusted the inspector's search paths.
        return executable | {"clear_env": True, "set": metadata_env, "remove": []}
    return executable | {
        "set": {key: value for key, value in metadata_env.items() if env.get(key) != value},
        "remove": sorted(env.keys() - metadata_env.keys()),
    }


def run_git_inspection(
    root, arguments, *, env, target, target_dir=None, input_bytes=b"", executable=None
):
    """Run inspection without writing build products to the producer checkout."""
    if executable is not None:
        result = subprocess.run(
            [executable, *arguments], cwd=root, env=env, input=input_bytes, capture_output=True
        )
    else:
        workspace = (
            temporary_workspace(None, prefix="sdk-cargo-git-")
            if target_dir is None
            else nullcontext(target_dir)
        )
        with workspace as build:
            result = cargo_tools.run(
                root,
                "cargo-registry",
                arguments,
                env=env,
                target=target,
                target_dir=build,
                input=input_bytes,
                capture_output=True,
            )
    if result.returncode:
        # Cargo's own diagnostics may include private arguments or configuration.
        lines = result.stderr.decode(errors="replace").splitlines()
        prefix = "Registry notices: "
        if lines and lines[-1].startswith(prefix):
            message = lines[-1].removeprefix(prefix)
            if message.startswith(CARGO_METADATA_FAILURE) or message in (
                "Selected dependency has no exact Cargo.lock identity",
                "Cargo resolved a different workspace root",
            ):
                raise RuntimeError(message)
            raise ValueError(message)
        raise RuntimeError("Cargo Git source inspection failed")
    return result.stdout
