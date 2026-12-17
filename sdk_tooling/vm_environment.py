"""Read VM Runner's environment contract."""

import os
import re
from collections.abc import Mapping, MutableMapping
from enum import StrEnum
from pathlib import Path


class Variable(StrEnum):
    """Variables owned by the VM Runner delivery boundary."""

    ARTIFACTS_DIR = "VM_RUNNER_ARTIFACTS_DIR"
    SOURCE_MANIFEST = "VM_RUNNER_SOURCE_MANIFEST"
    SOURCE_COMMIT = "VM_RUNNER_SOURCE_COMMIT"
    SOURCE_FINGERPRINT = "VM_RUNNER_SOURCE_FINGERPRINT"


def value(variable: Variable, environment: Mapping[str, str] | None = None) -> str | None:
    """Read one VM Runner variable from the selected environment."""
    env = os.environ if environment is None else environment
    return env.get(variable)


def set_value(
    environment: MutableMapping[str, str],
    variable: Variable,
    selected: str | Path | None,
) -> None:
    """Set or remove the selected variable in a child environment."""
    if selected is None:
        environment.pop(variable, None)
    else:
        environment[variable] = str(selected)


def _optional_path(variable: Variable, environment: Mapping[str, str] | None) -> Path | None:
    selected = value(variable, environment)
    if not selected:
        return None
    path = Path(selected)
    if not path.is_absolute():
        raise ValueError(f"{variable} must be an absolute path")
    return path


def artifacts_dir(environment: Mapping[str, str] | None = None) -> Path | None:
    """Destination selected by the controller for retained acceptance evidence."""
    return _optional_path(Variable.ARTIFACTS_DIR, environment)


def source_manifest(environment: Mapping[str, str] | None = None) -> Path | None:
    """Path to the controller's manifest of captured dependency bundles."""
    return _optional_path(Variable.SOURCE_MANIFEST, environment)


def source_identity(
    environment: Mapping[str, str] | None = None, *, require_fingerprint: bool = True
) -> tuple[str, str | None] | None:
    """Read a captured source identity. An explicit Git archive may omit the fingerprint."""
    commit = value(Variable.SOURCE_COMMIT, environment)
    fingerprint = value(Variable.SOURCE_FINGERPRINT, environment)
    if commit is None and fingerprint is None:
        return None
    if (require_fingerprint or fingerprint is not None) and not re.fullmatch(
        r"[0-9a-f]{64}", fingerprint or ""
    ):
        raise ValueError("Captured source requires a valid workspace SHA-256")
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit or ""):
        raise ValueError("Captured source requires the full source commit SHA")
    return commit, fingerprint
