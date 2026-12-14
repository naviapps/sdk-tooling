"""Run scoped first-party static checks without building or operating the product."""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from functools import cached_property
from pathlib import Path

from . import quality_core, vm_environment
from .artifacts import canonical_relative
from .git_context import repository_environment

SOURCE_MANIFEST_LIMIT = 16 * 1024 * 1024
_DPRINT_CONFIGS = (
    "dprint.json",
    "dprint.jsonc",
    ".dprint.json",
    ".dprint.jsonc",
    ".config/dprint.json",
    ".config/dprint.jsonc",
)


def _manifest_files(root):
    selected = vm_environment.source_files()
    if selected is None:
        return None
    path, digest = selected
    if path.parent.resolve(strict=True) != root or path.is_symlink() or not path.is_file():
        raise ValueError("Source selection requires the ordinary workspace manifest")
    with path.open("rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Source selection manifest must be an ordinary file")
        data = stream.read(SOURCE_MANIFEST_LIMIT + 1)
    if len(data) > SOURCE_MANIFEST_LIMIT or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Source selection manifest exceeds its bound or differs from SHA-256")
    document = json.loads(data.decode("utf-8"))
    if (
        not isinstance(document, dict)
        or set(document) != {"version", "files"}
        or type(document["version"]) is not int
        or document["version"] != 1
        or not isinstance(document["files"], list)
        or not document["files"]
        or len(document["files"]) > 100000
        or not all(isinstance(item, str) for item in document["files"])
    ):
        raise ValueError("Invalid source selection manifest")
    names = document["files"]
    if names != sorted(set(names)):
        raise ValueError("Source selection names must be sorted and unique")
    for name in names:
        if (
            canonical_relative(name) is None
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
            or name.casefold() == path.name.casefold()
        ):
            raise ValueError("Unsafe source selection name: " + name)
    return names


def source_files(root):
    """Select Git source or an explicitly bound CI snapshot, rejecting linked inputs."""
    root = Path(root).resolve(strict=True)
    return quality_core.source_files(
        root, names=_manifest_files(root), environment=repository_environment()
    )


def tool_pins(root):
    with (root / "mise.toml").open("rb") as manifest:
        return tomllib.load(manifest).get("tools", {})


class _DevelopmentTools:
    def __init__(self, root, *, env=None):
        self.root = root
        self.env = env
        self.executables = {}

    @cached_property
    def pins(self):
        return tool_pins(self.root)

    def require(self, name, configuration=None):
        setting = configuration or name
        if setting not in self.pins:
            raise RuntimeError(
                f"Required tool {name} is not pinned; add {setting} to {self.root}/mise.toml"
            )
        key = (name, setting)
        if key not in self.executables:
            overrides = {} if self.env is None else {"env": self.env}
            self.executables[key] = resolve_tool(self.root, name, self.pins[setting], **overrides)
        return self.executables[key]


def tool(root, name, configuration=None, *, env=None):
    """Require the repository's pinned developer tool; never install implicitly."""
    return _DevelopmentTools(root, env=env).require(name, configuration)


def resolve_tool(root, name, pin, *, env=None):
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


def workflow_linters(root, *, tools=None):
    """Pass declared script linters without relying on PATH discovery."""
    tools = tools or _DevelopmentTools(root)
    host = {"darwin": "macos", "win32": "windows"}.get(sys.platform, sys.platform)
    arguments = []
    for name in ("shellcheck", "ruff"):
        pin = tools.pins.get(name)
        platforms = pin.get("os") if isinstance(pin, dict) else None
        path = ""
        if pin is not None and (platforms is None or host in platforms):
            path = Path(tools.require(name)).absolute()
        # An empty flag disables PATH discovery for undeclared or out-of-scope tools.
        arguments.append(f"--{name}={path}")
    arguments.append("--pyflakes=")
    return arguments


def run(root, arguments, *, env=None):
    print("[quality] " + " ".join(map(str, arguments[:6])), flush=True)
    subprocess.run(list(map(str, arguments)), cwd=root, env=env, check=True)


def _default_policy(filename):
    package = Path(__file__).resolve().parent
    packaged = package / "policies" / filename
    if packaged.is_file():
        return packaged
    source = package.parent / f".{filename}"
    if source.is_file():
        return source
    raise RuntimeError(f"SDK Tooling is missing its bundled {filename} policy")


def format_with_dprint(root, paths, *, write, config=None, executable=None):
    run(
        root,
        [
            executable or tool(root, "dprint"),
            "fmt" if write else "check",
            "--config",
            config if config is not None else _default_policy("dprint.json"),
            *([] if config is not None else ["--config-discovery=false"]),
            *paths,
        ],
    )


def check(root, *, write=False, languages=None):
    root = Path(root).resolve(strict=True)
    files = source_files(root)
    tools = _DevelopmentTools(root)
    chosen = set(languages or quality_core.LANGUAGES)
    dprint_configuration = next((name for name in _DPRINT_CONFIGS if name in files), None)

    def format_paths(data_paths, shell_paths, write):
        if (
            data_paths
            and dprint_configuration is None
            and (not (root / "mise.toml").is_file() or "dprint" not in tools.pins)
        ):
            data_paths = []
        paths = [*data_paths, *(shell_paths if dprint_configuration is not None else [])]
        if paths:
            format_with_dprint(
                root,
                paths,
                write=write,
                config=dprint_configuration,
                executable=tools.require("dprint"),
            )

    def swiftlint_configuration():
        explicit = root / ".swiftlint.yml"
        return explicit if explicit.is_file() else _default_policy("swiftlint.yml")

    quality_core.check(
        root,
        files,
        tool=tools.require,
        run=run,
        format_paths=format_paths,
        swiftlint_configuration=swiftlint_configuration,
        write=write,
        languages=chosen,
    )
    if not write and "data" in chosen:
        definitions = [
            "./" + name
            for name in files
            if (name.startswith(".github/workflows/") and Path(name).suffix in {".yml", ".yaml"})
            or (
                name.startswith(".github/actions/")
                and Path(name).name in {"action.yml", "action.yaml"}
            )
        ]
        if definitions:
            configuration = next(
                (
                    root / name
                    for name in (".github/jactionlint.yaml", ".github/jactionlint.yml")
                    if name in files
                ),
                os.devnull,
            )
            run(
                root,
                [
                    tools.require("jactionlint"),
                    "--profile=correctness",
                    "--no-online",
                    "--config-file",
                    configuration,
                    *workflow_linters(root, tools=tools),
                    *definitions,
                ],
            )
    return 0


def add_arguments(parser):
    parser.add_argument("operation", choices=["check", "format"])
    parser.add_argument("--language", action="append", choices=quality_core.LANGUAGES)


def run_operation(args, *, root):
    return check(
        root,
        write=args.operation == "format",
        languages=args.language,
    )


def main(argv=None, *, root=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    return run_operation(parser.parse_args(argv), root=root or Path.cwd())
