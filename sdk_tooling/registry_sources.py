"""Configure locked Cargo metadata for native inspection."""

import os
import shutil
from pathlib import Path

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
