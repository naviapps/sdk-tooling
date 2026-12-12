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

from . import vm_environment
from .artifacts import canonical_relative
from .git_context import repository_environment

SOURCE_MANIFEST = ".navi-ci-source-files.json"
SOURCE_MANIFEST_LIMIT = 16 * 1024 * 1024
_DPRINT_CONFIGS = (
    "dprint.json",
    "dprint.jsonc",
    ".dprint.json",
    ".dprint.jsonc",
    ".config/dprint.json",
    ".config/dprint.jsonc",
)

EXCLUDED = {
    ".git",
    ".jj",
    ".build",
    ".native-build",
    ".vercel",
    "Artifacts",
    "ThirdParty",
    "vendor",
    "node_modules",
    "target",
    "bin",
    "obj",
    "build",
    "DerivedData",
    "dist",
}


def _manifest_files(root):
    selected = vm_environment.source_files()
    if selected is None:
        return None
    path, digest = selected
    if (
        path.name != SOURCE_MANIFEST
        or path.parent.resolve(strict=True) != root
        or path.is_symlink()
        or not path.is_file()
    ):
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
            or name.casefold() == SOURCE_MANIFEST
        ):
            raise ValueError("Unsafe source selection name: " + name)
    return names


def source_files(root):
    """Select Git source or an explicitly bound CI snapshot, rejecting linked inputs."""
    root = Path(root).resolve(strict=True)
    names = _manifest_files(root)
    explicit = names is not None
    if names is None:
        command = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
        data = subprocess.check_output(command, cwd=root, env=repository_environment())
        names = sorted(set(data.decode().rstrip("\0").split("\0")) - {""})
    result = []
    for name in names:
        relative = Path(name)
        directories = relative.parts[:-1]
        # Match directory names exactly: a Swift target named Target is source,
        # and an extensionless source file named build is not a build directory.
        if any(part in EXCLUDED for part in directories):
            continue
        path = root / relative
        if not path.is_file():
            if explicit:
                raise ValueError("Selected source is missing or not an ordinary file: " + name)
            continue
        resolved = path.resolve()
        if os.fspath(resolved) != os.fspath(path):
            # The root is already canonical. Probe the individual components
            # only when resolution changed the path. Compare exact spellings
            # to catch links differing only by case on case-sensitive Windows directories.
            if path.is_symlink() or any(
                parent.is_symlink() for parent in path.parents if parent != root
            ):
                raise ValueError("Static checks require ordinary first-party files: " + name)
            if not resolved.is_relative_to(root):
                raise ValueError("Static check input escapes the repository: " + name)
        result.append(name)
    return result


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


def format_with_dprint(root, paths, *, write, config=None, executable=None):
    run(
        root,
        [
            executable or tool(root, "dprint"),
            "fmt" if write else "check",
            "--config",
            config or ".dprint.json",
            *paths,
        ],
    )


def check(root, *, write=False, languages=None, dotnet=False):
    root = Path(root).resolve(strict=True)
    files = source_files(root)
    tools = _DevelopmentTools(root)
    chosen = set(languages or ("python", "swift", "rust", "shell", "data"))
    configuration = next((name for name in _DPRINT_CONFIGS if name in files), None)

    def by_suffix(*suffixes):
        return ["./" + name for name in files if Path(name).suffix in suffixes]

    if "python" in chosen and (paths := by_suffix(".py")):
        executable = tools.require("ruff")
        if not write:
            run(root, [executable, "check", *paths])
        run(root, [executable, "format", *([] if write else ["--check"]), *paths])
    data_paths = []
    if "data" in chosen and configuration:
        data_paths = [
            "./" + name
            for name in files
            if Path(name).suffix in {".json", ".jsonc", ".toml", ".yml", ".yaml", ".md"}
            and not Path(name).name.upper().startswith(("CHANGELOG", "HISTORY"))
        ]
    shell_paths = by_suffix(".sh") if "shell" in chosen and os.name != "nt" else []
    if data_paths or shell_paths:
        format_with_dprint(
            root,
            [*data_paths, *shell_paths],
            write=write,
            config=configuration,
            executable=tools.require("dprint"),
        )
    if shell_paths and not write:
        for path in shell_paths:
            run(root, ["bash", "-n", path])
        run(root, [tools.require("shellcheck"), *shell_paths])
    if "swift" in chosen and (paths := by_suffix(".swift")) and sys.platform == "darwin":
        run(
            root,
            [
                "xcrun",
                "swift-format",
                "format" if write else "lint",
                *(["--in-place"] if write else ["--strict"]),
                "--parallel",
                *paths,
            ],
        )
        if not write:
            env = dict(os.environ, SCRIPT_INPUT_FILE_COUNT=str(len(paths)))
            env.update({f"SCRIPT_INPUT_FILE_{i}": str(root / path) for i, path in enumerate(paths)})
            run(
                root,
                [
                    tools.require("swiftlint"),
                    "lint",
                    "--strict",
                    "--quiet",
                    "--disable-sourcekit",
                    "--config",
                    str(root / ".swiftlint.yml"),
                    "--use-script-input-files",
                ],
                env=env,
            )
    if "rust" in chosen and (root / "Cargo.toml").is_file():
        for manifest in [root / "Cargo.toml", root / "bindings/web/rust/Cargo.toml"]:
            if manifest.is_file():
                run(
                    root,
                    [
                        "cargo",
                        "fmt",
                        "--manifest-path",
                        manifest,
                        "--all",
                        *([] if write else ["--", "--check"]),
                    ],
                )
        if not write:
            run(root, [tools.require("cargo-machete", "github:bnjbvr/cargo-machete"), root])
    if dotnet:
        # dotnet format requires a trailing slash for a recursive directory glob.
        directories = [
            directory
            for directory in (
                "bindings/dotnet/",
                "fixtures/consumers/dotnet/",
                "fixtures/acceptance/windows/",
            )
            if any(name.startswith(directory) and name.endswith(".cs") for name in files)
        ]
        if directories:
            run(
                root,
                [
                    os.environ.get("DOTNET_BIN", "dotnet"),
                    "format",
                    "whitespace",
                    ".",
                    "--folder",
                    *([] if write else ["--verify-no-changes"]),
                    "--include",
                    *directories,
                    "--exclude",
                    *(
                        directory + output
                        for directory in directories
                        for output in ("obj/", "bin/")
                    ),
                ],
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
    parser.add_argument(
        "--language", action="append", choices=["python", "swift", "rust", "shell", "data"]
    )
    parser.add_argument(
        "--dotnet",
        action="store_true",
        help="Include managed whitespace; build analyzers run in managed acceptance",
    )


def run_operation(args, *, root):
    return check(
        root,
        write=args.operation == "format",
        languages=args.language,
        dotnet=args.dotnet,
    )


def main(argv=None, *, root=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    return run_operation(parser.parse_args(argv), root=root or Path.cwd())
