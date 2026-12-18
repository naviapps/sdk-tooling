"""Execute SDK-owned Python fixtures with the selected SDK Tooling package."""

import os
import re
import subprocess
import sys
import tomllib
from importlib import import_module
from pathlib import Path

from . import cargo_tools
from .artifacts import hashes
from .git_context import REPOSITORY_VARIABLES_SOURCE, repository_environment
from .manifest import MANIFEST

_TOOLING_ROOT = Path(__file__).resolve().parents[1]
_SOURCE_EXCLUSIONS = "sdk_tooling/source-excludes.txt"
_EXCLUDED = frozenset(
    (cargo_tools.source_root() / _SOURCE_EXCLUSIONS).read_text(encoding="utf-8").splitlines()
)
_FIXTURE_SOURCE_EXTENSIONS = {
    ".c",
    ".h",
    ".in",
    ".json",
    ".ps1",
    ".py",
    ".rs",
    ".swift",
    ".toml",
}
_FIXTURE_BOOTSTRAP = """
from pathlib import Path
import runpy
import sys

tooling, sdk, method, *arguments = sys.argv[1:]
sys.path[:0] = [tooling, sdk]
import sdk_tooling

if method == "-m":
    if not arguments:
        raise SystemExit("A Python module is required")
    sys.argv = arguments
    runpy.run_module(arguments[0], run_name="__main__", alter_sys=True)
else:
    path = Path(sdk, method).resolve(strict=True)
    if not path.is_relative_to(sdk) or not path.is_file():
        raise SystemExit("Python fixture must be an ordinary file inside the SDK")
    sys.path.insert(0, str(path.parent))
    sys.argv = [str(path), *arguments]
    runpy.run_path(str(path), run_name="__main__")
"""


def python_command(root, *arguments):
    if not arguments:
        raise ValueError("Select an SDK Python script or -m module")
    return [
        sys.executable,
        "-I",
        "-B",
        "-S",
        "-c",
        f"exec({_FIXTURE_BOOTSTRAP!r})",
        str(_TOOLING_ROOT),
        str(Path(root).resolve(strict=True)),
        *map(str, arguments),
    ]


def tooling_command(*arguments, root=None):
    return python_command(root or Path.cwd(), "-m", "sdk_tooling", *arguments)


def load(name):
    if not re.fullmatch(r"[a-z_]+(?:\.[a-z_]+)*", name):
        raise ValueError("Invalid SDK Tooling module")
    return import_module(f"sdk_tooling.{name}")


def mise_configuration(root):
    path = Path(root).resolve(strict=True) / "mise.toml"
    if not path.exists() and not path.is_symlink():
        return {}
    if path.resolve() != path or not path.is_file():
        raise ValueError("Expected an ordinary mise.toml at the SDK root")
    return tomllib.loads(path.read_text(encoding="utf-8"))


def git(root, *arguments):
    command = ["git", "-c", "core.hooksPath=" + os.devnull]
    if root is not None:
        command += ["-C", str(root)]
    try:
        return subprocess.check_output(
            [*command, *arguments],
            env=dict(
                repository_environment(),
                GIT_TERMINAL_PROMPT="0",
                GIT_NO_REPLACE_OBJECTS="1",
                GIT_NO_LAZY_FETCH="1",
            ),
            stderr=subprocess.PIPE,
            timeout=60,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise RuntimeError("SDK source Git operation failed") from None


def support_inputs(root=None):
    root = Path(root or Path.cwd()).resolve(strict=True)
    package = _TOOLING_ROOT / "sdk_tooling"
    tooling = [
        path
        for path in package.rglob("*.py")
        if not _EXCLUDED.intersection(path.relative_to(package).parts[:-1])
    ]
    rust_root = cargo_tools.source_root(package=package)
    rust_helpers = (
        _SOURCE_EXCLUSIONS,
        REPOSITORY_VARIABLES_SOURCE,
        "crates/cargo-consumer-identity/src/main.rs",
        "crates/cargo-consumer-identity/src/bin/sdk-cargo-build-receipt.rs",
        "crates/c_header.rs",
        "crates/macos-inspector/src/lib.rs",
        "crates/pe_header.rs",
        "crates/windows-pe/src/lib.rs",
    )
    inputs = {
        "@sdk-tooling/" + key: value
        for key, value in (
            hashes(tooling, _TOOLING_ROOT)
            | hashes((rust_root / name for name in rust_helpers), rust_root)
            | cargo_tools.c_declaration_inputs(package=package)
            | cargo_tools.registry_inputs(package=package)
        ).items()
    }
    declarations = [root / name for name in (MANIFEST, "mise.toml") if (root / name).is_file()]
    distribution_scripts = sorted((root / "distribution").glob("*.py"))
    fixture_inputs = []
    for fixture in (root / "fixtures/consumers", root / "fixtures/acceptance"):
        for directory, subdirectories, filenames in fixture.walk():
            subdirectories[:] = [name for name in subdirectories if name not in _EXCLUDED]
            fixture_inputs.extend(
                directory / name
                for name in filenames
                if name == "Cargo.lock" or Path(name).suffix in _FIXTURE_SOURCE_EXTENSIONS
            )
    return inputs | hashes([*declarations, *distribution_scripts, *fixture_inputs], root)
