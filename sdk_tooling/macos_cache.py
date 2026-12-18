"""Restore or retain native snapshots around the immutable macOS producer."""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

from . import artifacts, cargo_tools, macos_framework, macos_source, manifest

CACHE_DIRECTORY_ENV = "SDK_MACOS_FRAMEWORK_CACHE"
_HELPER_ENV = {
    "CARGO_HOME",
    "CARGO_NET_OFFLINE",
    "DEVELOPER_DIR",
    "HOME",
    "PATH",
    "RUSTUP_AUTO_INSTALL",
    "RUSTUP_HOME",
    "RUSTUP_TOOLCHAIN",
    "TMPDIR",
}
_CACHE_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


def _private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError(f"Expected an owned directory without shared write access: {path}")


class _CacheTool:
    def __init__(self, directory, producer, package, revision, products, environment):
        target = directory / ".tooling"
        _private_directory(directory)
        _private_directory(target)
        build_environment = {
            name: value for name, value in environment.items() if name in _HELPER_ENV
        }
        build_environment.update(
            RUSTC_WRAPPER="",
            RUSTC_WORKSPACE_WRAPPER="",
            CARGO_ENCODED_RUSTFLAGS="",
        )
        self.executable = cargo_tools.build_executable(
            cargo_tools.source_root(),
            "macos-inspector",
            "sdk-macos-cache",
            env=build_environment,
            target_dir=target,
        )
        self.request = {
            "directory": str(directory),
            "checkout": str(producer.root),
            "package": package,
            "revision": revision,
            "producer": producer.tooling_revision,
            "product": producer.product,
            "products": products,
            "tooling": {
                path.name: artifacts.file_sha256(path)
                for path in (
                    Path(__file__),
                    *(
                        Path(module.__file__)
                        for module in (macos_framework, macos_source, manifest)
                    ),
                )
            },
        }

    def run(self, environment, *, expected_key=None):
        return subprocess.run(
            [self.executable],
            input=json.dumps(self.request | {"expected_key": expected_key}).encode(),
            cwd=self.request["checkout"],
            env=environment,
            capture_output=True,
            check=True,
            timeout=45,
        ).stdout


class MacOSFrameworkCache:
    def __init__(self, directory):
        self.directory = Path(directory)

    def prepare(self, producer, package, revision, products, *, verify_source):
        """Restore into a cold checkout or build and publish. False uses the usual path."""
        destination = producer.root / "Artifacts"
        if (
            os.name != "posix"
            or os.path.lexists(destination)
            or not self.directory.is_absolute()
            or self.directory.resolve().is_relative_to(producer.root)
            or not verify_source()
        ):
            return False
        try:
            environment = producer.selected_environment()
            if environment is None:
                return False
            directory = self.directory.parent.resolve() / self.directory.name
            tool = _CacheTool(directory, producer, package, revision, products, environment)
            result = json.loads(tool.run(environment))
        except _CACHE_ERRORS:
            return False
        key, installed = result["key"], result["installed"]
        if installed is not None:
            if producer.verify(check=False, env=environment) and verify_source():
                print(f"Reused verified pinned SDK frameworks: {package}", flush=True)
                return True
            current = destination.lstat()
            if (current.st_dev, current.st_ino) != (installed["device"], installed["inode"]):
                raise ValueError("SDK artifacts changed during cache verification")
            shutil.rmtree(destination)

        producer.ensure(available=False)
        if verify_source():
            try:
                environment = producer.selected_environment()
                if environment is not None:
                    tool.run(environment, expected_key=key)
            except _CACHE_ERRORS:
                print(f"Could not retain pinned SDK frameworks: {package}", flush=True)
        return True
