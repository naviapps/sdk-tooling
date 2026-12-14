"""Select and check first-party sources with a caller's developer tool policy."""

import os
import subprocess
import sys
from pathlib import Path

LANGUAGES = ("python", "swift", "rust", "shell", "data")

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


def source_files(root, *, names=None, environment=None):
    """Select Git worktree files or validate an explicit source inventory."""
    root = Path(root).resolve(strict=True)
    explicit = names is not None
    if names is None:
        command = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
        data = subprocess.check_output(command, cwd=root, env=environment)
        names = sorted(set(os.fsdecode(data).split("\0")) - {""})
    result = []
    for name in names:
        relative = Path(name)
        if not relative.parts or relative.anchor or ".." in relative.parts:
            raise ValueError("Static check input escapes the repository: " + name)
        # Match names exactly: an SDK target named Target is first-party source.
        if EXCLUDED.intersection(relative.parts[:-1]):
            continue
        path = root / relative
        if path.is_symlink():
            raise ValueError("Static checks require ordinary first-party files: " + name)
        if not path.is_file():
            if explicit:
                raise ValueError("Selected source is missing or not an ordinary file: " + name)
            continue
        resolved = path.resolve()
        if os.fspath(resolved) != os.fspath(path):
            # The root is canonical. Compare exact spellings before checking parents,
            # including links differing only by case on case-sensitive Windows directories.
            if any(parent.is_symlink() for parent in path.parents if parent != root):
                raise ValueError("Static checks require ordinary first-party files: " + name)
            if not resolved.is_relative_to(root):
                raise ValueError("Static check input escapes the repository: " + name)
        result.append(name)
    return result


def check(
    root,
    files,
    *,
    tool,
    run,
    format_paths,
    swiftlint_configuration,
    write=False,
    languages=None,
    include_data=None,
):
    chosen = set(languages or LANGUAGES)

    def by_suffix(*suffixes):
        return ["./" + name for name in files if Path(name).suffix in suffixes]

    if "python" in chosen and (paths := by_suffix(".py")):
        executable = tool("ruff")
        if not write:
            run(root, [executable, "check", *paths])
        run(root, [executable, "format", *([] if write else ["--check"]), *paths])
    data_paths = []
    if "data" in chosen:
        data_paths = [
            "./" + name
            for name in files
            if Path(name).suffix in {".json", ".jsonc", ".toml", ".yml", ".yaml", ".md"}
            and not Path(name).name.upper().startswith(("CHANGELOG", "HISTORY"))
            and (include_data is None or include_data(name))
        ]
    shell_paths = by_suffix(".sh") if "shell" in chosen and os.name != "nt" else []
    if data_paths or shell_paths:
        format_paths(data_paths, shell_paths, write)
    if shell_paths and not write:
        for path in shell_paths:
            run(root, ["bash", "-n", path])
        run(root, [tool("shellcheck"), *shell_paths])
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
            configuration = (
                swiftlint_configuration()
                if callable(swiftlint_configuration)
                else swiftlint_configuration
            )
            env = dict(os.environ, SCRIPT_INPUT_FILE_COUNT=str(len(paths)))
            env.update({f"SCRIPT_INPUT_FILE_{i}": str(root / path) for i, path in enumerate(paths)})
            run(
                root,
                [
                    tool("swiftlint"),
                    "lint",
                    "--strict",
                    "--quiet",
                    "--disable-sourcekit",
                    "--config",
                    str(configuration),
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
            run(root, [tool("cargo-machete", "github:bnjbvr/cargo-machete"), root])
