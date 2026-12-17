"""Fingerprint the inputs to a standard pinned macOS SDK source build."""

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tomllib
import unicodedata
from pathlib import Path

_BUILD_ENV_DEFAULTS = {
    "CARGO_BUILD_JOBS",
    "CARGO_HOME",
    "CARGO_MANIFEST_DIR",
    "CARGO_MANIFEST_PATH",
    "CARGO_NET_OFFLINE",
    "DYLD_FALLBACK_LIBRARY_PATH",
    "RUST_LOG",
    "RUST_RECURSION_COUNT",
    "RUSTUP_AUTO_INSTALL",
    "RUSTUP_HOME",
    "RUSTUP_TOOLCHAIN",
    "RUSTUP_TOOLCHAIN_SOURCE",
    "UV_OFFLINE",
}
_BUILD_ENV_PREFIXES = (
    "AR_",
    "BINDGEN_",
    "CARGO_",
    "CC",
    "CFLAGS",
    "CMAKE_",
    "CODESIGN_",
    "CPPFLAGS",
    "CXX",
    "DISTCC_",
    "DYLD_",
    "HOST_",
    "LD_",
    "LDFLAGS",
    "PKG_CONFIG",
    "PYTHON",
    "RUST",
    "SDKROOT",
    "TARGET_",
    "UV_",
)
_BUILD_ENV_OVERRIDES = {
    "AR",
    "AS",
    "BASH_ENV",
    "CARGO",
    "COMPILER_PATH",
    "CPATH",
    "C_INCLUDE_PATH",
    "CPLUS_INCLUDE_PATH",
    "ENV",
    "GCC_EXEC_PREFIX",
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_WORK_TREE",
    "LD",
    "LIBRARY_PATH",
    "LIPO",
    "MACOSX_DEPLOYMENT_TARGET",
    "NM",
    "OBJCFLAGS",
    "OBJCXXFLAGS",
    "RANLIB",
    "STRIP",
    "SOURCE_DATE_EPOCH",
    "TARGET",
    "ZERO_AR_DATE",
}
_DARWIN_TARGETS = ("aarch64-apple-darwin", "x86_64-apple-darwin")
_PATH_TOOLS = (
    "sh",
    "git",
    "python",
    "python3",
    "uvx",
    "rustc",
    "cargo",
    "cbindgen",
    "cc",
    "xcrun",
    "codesign",
)


def _custom_build(environment):
    # Cargo uses a signed 32-bit count and also accepts host-dependent values.
    jobs = re.fullmatch(r"\+?0*([1-9][0-9]{0,9})", environment.get("CARGO_BUILD_JOBS", "1"))
    if jobs is None or int(jobs[1]) > 2_147_483_647:
        return True
    return any(
        name not in _BUILD_ENV_DEFAULTS
        and not name.startswith("CARGO_PKG_")
        and (name in _BUILD_ENV_OVERRIDES or name.startswith(_BUILD_ENV_PREFIXES))
        for name in environment
    )


def _tool_identity(path):
    path = Path(path).resolve(strict=True)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Expected an ordinary native tool input")
    return str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _path_tool(name, environment):
    path = shutil.which(name, path=environment["PATH"])
    if path is None or not Path(path).is_absolute():
        raise ValueError("Expected a native tool on the absolute producer path")
    return path


def _path_lookup(path):
    # Preserve lookup order for every executable. Disjoint directories can
    # move in PATH without changing which commands a build can select.
    directories = dict.fromkeys(path.split(os.pathsep))
    commands = {}
    for directory in directories:
        try:
            with os.scandir(directory) as entries:
                names = {
                    unicodedata.normalize("NFC", entry.name).casefold()
                    for entry in entries
                    if os.access(entry.path, os.X_OK) and entry.is_file()
                }
        except (FileNotFoundError, NotADirectoryError):
            continue
        for name in names:
            commands.setdefault(name, []).append(directory)
    return sorted(directories), commands


def _configured(cwd, cargo_home, config_home, config_directories):
    cargo_directories = [cargo_home, *(parent / ".cargo" for parent in (cwd, *cwd.parents))]
    if any(
        os.path.lexists(directory / name)
        for directory in cargo_directories
        for name in ("config", "config.toml")
    ):
        return True
    uv_directories = [config_home, *(Path(path) for path in config_directories.split(os.pathsep))]
    if any(
        os.path.lexists(directory / "uv.toml")
        for directory in (
            cwd,
            *cwd.parents,
            *(path / "uv" for path in uv_directories),
            Path("/etc/uv"),
        )
    ):
        return True
    for parent in (cwd, *cwd.parents):
        path = parent / "pyproject.toml"
        if os.path.lexists(path) and "uv" in tomllib.loads(path.read_text()).get("tool", {}):
            return True
    return False


def _rust_runtime(sysroot):
    if not sysroot.is_absolute():
        raise ValueError("Expected an absolute Rust sysroot")
    library = sysroot / "lib"
    files = list(library.glob("*.dylib"))
    for target in _DARWIN_TARGETS:
        target_library = library / "rustlib" / target / "lib"
        if not any(target_library.glob("libstd*.rlib")):
            raise ValueError("The pinned Rust compiler lacks a Darwin target")
        files.extend(file for file in target_library.rglob("*") if not file.is_dir())
    return [_tool_identity(file) for file in sorted(files)]


def build_key(producer, revision, tooling_inputs):
    """Identify a pinned build using the effective producer environment."""
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision):
        return None
    root = producer.root
    try:
        selected = producer.selected_environment()
        if selected is None or _custom_build(selected):
            return None

        def probe(*command, environment=selected, strip=True):
            output = subprocess.check_output(
                command, cwd=root, env=environment, stderr=subprocess.DEVNULL, text=True, timeout=10
            )
            return output.strip() if strip else output

        mise = _path_tool("mise", selected)
        configuration = root / "mise.toml"
        committed = probe("git", "--no-optional-locks", "show", f"{revision}:mise.toml")
        if configuration.read_text(encoding="utf-8").strip() != committed:
            return None
        task = json.loads(probe(mise, "tasks", "info", "sdk-tooling", "--json"))
        command = tomllib.loads(committed)["tasks"]["sdk-tooling"]["run"]
        if (
            task["source"] != str(configuration)
            or task["config_sources"] != [str(configuration)]
            or task["dir"] != str(root)
            or task["run"] != [command]
            or any(
                task.get(name)
                for name in (
                    "depends",
                    "depends_post",
                    "daemons",
                    "secrets",
                    "wait_for",
                    "env",
                    "tools",
                    "shell",
                    "interactive",
                    "raw",
                    "file",
                    "skip_if",
                    "outputs",
                    "sources",
                )
            )
            or task["cache"]["enabled"]
            or probe(mise, "settings", "get", "unix_default_inline_shell_args")
            != "sh -o errexit -c"
        ):
            return None
        effective = selected | json.loads(probe(mise, "env", "--json"))
        if (
            _custom_build(effective)
            or effective["RUSTUP_TOOLCHAIN"] != selected["RUSTUP_TOOLCHAIN"]
            or any(
                not Path(entry).is_absolute() or Path(entry).is_relative_to(root)
                for entry in effective["PATH"].split(os.pathsep)
            )
        ):
            return None
        # mise omits removed variables from its JSON environment.
        jobs = effective.get("CARGO_BUILD_JOBS")
        if (
            jobs is not None
            and probe(mise, "exec", "--", "/usr/bin/printenv", "CARGO_BUILD_JOBS", strip=False)
            != f"{jobs}\n"
        ):
            return None
        home = Path(effective["HOME"])
        homes = {
            name: Path(effective.get(name, home / default))
            for name, default in (
                ("CARGO_HOME", ".cargo"),
                ("RUSTUP_HOME", ".rustup"),
                ("XDG_CONFIG_HOME", ".config"),
            )
        }
        if any(not path.is_absolute() for path in (home, *homes.values())) or _configured(
            root,
            homes["CARGO_HOME"],
            homes["XDG_CONFIG_HOME"],
            effective.get("XDG_CONFIG_DIRS") or "/etc/xdg",
        ):
            return None

        tools = {name: _path_tool(name, effective) for name in _PATH_TOOLS}
        rustc = tools["rustc"]
        if Path(rustc).parent != Path(tools["cargo"]).parent or Path(rustc).parent != Path(
            selected["PATH"].split(os.pathsep, 1)[0]
        ):
            return None

        def effective_probe(*command):
            return probe(*command, environment=effective)

        xcrun = tools["xcrun"]
        inputs = {
            "schema": 3,
            "revision": revision,
            "producer": producer.tooling_revision,
            "product": producer.product,
            "tooling": tooling_inputs,
            "host": [platform.machine(), effective_probe("/usr/bin/sw_vers", "-buildVersion")],
            "xcode": [
                effective_probe(xcrun, "xcodebuild", "-version"),
                effective_probe(xcrun, "--sdk", "macosx", "--show-sdk-path"),
                effective_probe(xcrun, "--sdk", "macosx", "--show-sdk-build-version"),
                [
                    _tool_identity(effective_probe(xcrun, "--find", name))
                    for name in ("clang", "ld", "lipo", "strip")
                ],
            ],
            "mise": _tool_identity(mise),
            "tools": {name: _tool_identity(path) for name, path in tools.items()},
            "versions": [
                effective_probe(tools[name], *flags)
                for name, flags in (
                    ("rustc", ("-vV",)),
                    ("cargo", ("-V",)),
                    ("cbindgen", ("--version",)),
                    ("uvx", ("--version",)),
                    ("python", ("--version",)),
                )
            ],
            "rust_runtime": _rust_runtime(Path(effective_probe(rustc, "--print", "sysroot"))),
            "home": str(home.resolve(strict=True)),
            "homes": {name: str(path.resolve()) for name, path in homes.items()},
            "path": _path_lookup(effective["PATH"]),
            "environment": {
                # Build scripts can observe the original job count spelling.
                name: effective.get(name)
                for name in (
                    "CARGO_BUILD_JOBS",
                    "DEVELOPER_DIR",
                    "DYLD_FALLBACK_LIBRARY_PATH",
                    "LANG",
                    "LC_ALL",
                    "LC_CTYPE",
                    "TMPDIR",
                    "XDG_CACHE_HOME",
                    "XDG_CONFIG_DIRS",
                )
            },
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return None
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
