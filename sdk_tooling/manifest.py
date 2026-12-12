"""Read an SDK Tooling manifest."""

import hashlib
import json
import re
import tomllib
from pathlib import Path

MANIFEST = "sdk-tooling.toml"
NATIVE_SECTION_INPUT = f"{MANIFEST}#native"
SECTIONS = {"tooling", "native", "checks", "distribution"}


def read_section(root, name, *, required=True):
    path = Path(root).resolve(strict=True) / MANIFEST
    if not path.exists() and not path.is_symlink() and not required:
        return None
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"Expected an ordinary {path.name} at the SDK root")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    if unknown := data.keys() - SECTIONS:
        raise ValueError(f"Unknown {MANIFEST} section: {', '.join(sorted(unknown))}")
    if name not in data and not required:
        return None
    value = data.get(name)
    if not isinstance(value, dict):
        raise ValueError(f"Declare [{name}] in {MANIFEST}")
    return value


def tooling_revision(root):
    """Return the producer's declared immutable tooling revision, if present."""
    settings = read_section(root, "tooling", required=False)
    if settings is None:
        return None
    revision = settings.get("revision")
    if (
        settings.keys() != {"revision"}
        or not isinstance(revision, str)
        or not re.fullmatch(r"[a-f0-9]{40}", revision)
    ):
        raise ValueError("Declare only a full lowercase Git SHA in [tooling].revision")
    return revision


def native_section_sha256(root):
    """Hash the canonical build declaration independently of check settings."""
    section = read_section(root, "native")
    canonical = json.dumps(section, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
