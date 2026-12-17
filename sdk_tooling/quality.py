"""Resolve declared build tools and forward the quality command to Rust."""

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

from .git_context import repository_environment


def tool_pins(root):
    with (root / "mise.toml").open("rb") as manifest:
        return tomllib.load(manifest).get("tools", {})


def tool(root, name, configuration=None, *, env=None):
    """Require the repository's pinned developer tool; never install implicitly."""
    setting = configuration or name
    pins = tool_pins(root)
    if setting not in pins:
        raise RuntimeError(f"Required tool {name} is not pinned; add {setting} to {root}/mise.toml")
    pin = pins[setting]
    search = {} if env is None else {"path": env["PATH"]}
    executable = shutil.which(name, **search)
    if executable is None:
        raise RuntimeError(f"Missing {name}; run mise install in {root}")
    version = pin["version"] if isinstance(pin, dict) else pin
    overrides = {} if env is None else {"env": env}
    actual = subprocess.check_output([executable, "--version"], text=True, **overrides).strip()
    if not re.search(r"(?<![\d.])" + re.escape(version) + r"(?![\d.])", actual):
        raise RuntimeError(f"{name} differs from mise.toml: {actual}")
    return executable


def run_quality(root, arguments):
    package = Path(__file__).resolve().parent
    relative = Path("crates/quality/Cargo.toml")
    manifest = package.parent / relative
    if not manifest.is_file():
        manifest = package / "quality-source" / relative
    return subprocess.run(
        [
            "cargo",
            "run",
            "--quiet",
            "--locked",
            "--target",
            "host-tuple",
            "--target-dir",
            root / "target" / "sdk-quality",
            "--manifest-path",
            manifest,
            "--",
            *arguments,
        ],
        cwd=root,
        env=repository_environment(),
    ).returncode
