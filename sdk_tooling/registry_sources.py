"""Resolve locked Cargo inputs and inspect candidate sources offline."""

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path, PurePosixPath

_CACHE_MARKERS = {".cargo-checksum.json", ".cargo-ok"}
_GIT_INSPECTION_OPTIONS = (
    "-c",
    "core.hooksPath=" + os.devnull,
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.longpaths=true",
)


def _package_identity(package):
    return package["name"], package["version"], package.get("source")


def lock_index(data):
    """Index Cargo.lock identities and reject ambiguous entries on lookup."""
    records = {}
    for package in tomllib.loads(data.decode()).get("package", []):
        identity = _package_identity(package)
        records[identity] = None if identity in records else package
    return records


def locked_package(records, package):
    record = records.get(_package_identity(package))
    if record is None:
        raise RuntimeError("Selected dependency has no exact Cargo.lock identity")
    return record


def offline_command(arguments, root, env, *, operation, input_bytes=None):
    options = {"input": input_bytes} if input_bytes is not None else {}
    try:
        return subprocess.check_output(
            arguments, cwd=root, env=env, stderr=subprocess.PIPE, timeout=120, **options
        )
    except subprocess.TimeoutExpired:
        failure = "timed out"
    except subprocess.CalledProcessError as error:
        failure = f"exited with status {error.returncode}"
    except OSError:
        failure = "could not start or communicate with the subprocess"
    except subprocess.SubprocessError:
        failure = "subprocess failed"
    # Only the fixed operation label is safe to retain from this inspection.
    raise RuntimeError(
        f"Offline Cargo dependency inspection failed ({operation}): {failure}"
    ) from None


def inspection_runner(crate, env):
    """Create a local Git inspection command rooted at the selected crate."""
    environment = {key: value for key, value in env.items() if not key.upper().startswith("GIT_")}
    environment.update(
        GIT_ALLOW_PROTOCOL="",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
    )

    def git(operation, *arguments, **options):
        return offline_command(
            ["git", *_GIT_INSPECTION_OPTIONS, *arguments],
            crate,
            environment,
            operation=operation,
            **options,
        )

    return git


def locked_metadata(root, target, env, *, read=None):
    """Resolve an explicit target offline, using the caller's runner if supplied."""
    command = [
        "cargo",
        "metadata",
        "--locked",
        "--offline",
        "--format-version",
        "1",
        "--filter-platform",
        target,
    ]
    output = (
        offline_command(command, root, env, operation="Cargo metadata")
        if read is None
        else read(command)
    )
    metadata = json.loads(output)
    if Path(metadata["workspace_root"]).resolve() != Path(root).resolve():
        raise RuntimeError("Cargo resolved a different workspace root")
    return metadata


def cached_metadata(root, env):
    """Resolve one locked workspace graph per target in the current operation."""

    @cache
    def load(target):
        return locked_metadata(root, target, env)

    return load


def selected_packages(metadata, names):
    """Return selected descriptors, workspace members, and features from Cargo metadata."""
    packages = {package["id"]: package for package in metadata["packages"]}
    members = set(metadata["workspace_members"])
    nodes = {node["id"]: node for node in metadata["resolve"]["nodes"]}
    pending = []
    for name in names:
        roots = [
            identity
            for identity in metadata["workspace_members"]
            if packages[identity]["name"] == name
        ]
        if len(roots) != 1:
            raise ValueError("Missing unambiguous selected workspace package: " + name)
        pending.extend(roots)

    selected, features = {}, {}
    while pending:
        identity = pending.pop()
        if identity in selected:
            continue
        node = nodes[identity]
        selected[identity] = packages[identity]
        features[identity] = sorted(node.get("features", []))
        pending.extend(
            dependency["pkg"]
            for dependency in node["deps"]
            if any(kind["kind"] in (None, "build") for kind in dependency["dep_kinds"])
        )
    return selected, members.intersection(selected), features


def select_targets(metadata, names, targets):
    """Merge selected packages and track each target's selected features."""
    selected, workspace, features = {}, set(), {}
    for target in targets:
        packages, members, target_features = selected_packages(metadata(target), names)
        workspace.update(members)
        for identity, package in packages.items():
            if selected.setdefault(identity, package) != package:
                raise RuntimeError("Cargo package descriptor changed between targets")
            features.setdefault(identity, {})[target] = target_features[identity]
    return selected, workspace, features


def _relative(name: str) -> PurePosixPath:
    if not isinstance(name, str):
        raise ValueError("Unsafe relative source or notice path")
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != name
        or ".." in path.parts
        or "\\" in name
        or ":" in name
    ):
        raise ValueError("Unsafe relative source or notice path")
    return path


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def verify_checksum(content: bytes, checksum: str) -> None:
    """Require the exact compressed archive bytes admitted by Cargo.lock."""
    _require_checksum(_digest(content), checksum)


def _require_checksum(digest: str, checksum: str) -> None:
    if not isinstance(checksum, str) or not re.fullmatch(r"[a-f0-9]{64}", checksum):
        raise ValueError("Registry archive requires a locked checksum")
    if digest != checksum:
        raise ValueError("Registry archive differs from its locked checksum")


def index_archive(content: bytes, directory: str, checksum: str) -> tuple[dict[str, str], bytes]:
    """Return hashes of regular archive members and the original Cargo manifest."""
    verify_checksum(content, checksum)
    return _index_verified_archive(content, directory)


def _index_verified_archive(content: bytes, directory: str) -> tuple[dict[str, str], bytes]:
    digests, manifest = {}, None
    try:
        with tarfile.open(fileobj=io.BytesIO(content), mode="r|gz") as archive:
            for member in archive:
                name = _relative(member.name)
                if name.parts[0] != directory:
                    raise ValueError("Registry archive has an unexpected package root")
                if member.isdir():
                    continue
                if not member.isfile() or len(name.parts) < 2:
                    raise ValueError("Registry archive contains a link or unsupported entry")
                relative = name.relative_to(directory).as_posix()
                if relative in digests:
                    raise ValueError("Registry archive contains duplicate source files")
                with archive.extractfile(member) as stream:
                    if relative == "Cargo.toml":
                        manifest = stream.read()
                        digests[relative] = _digest(manifest)
                    else:
                        digests[relative] = hashlib.file_digest(stream, "sha256").hexdigest()
    except (tarfile.TarError, EOFError, OSError) as error:
        raise ValueError("Cannot read the locked registry archive") from error
    if manifest is None:
        raise ValueError("Registry archive has no package manifest")
    return dict(sorted(digests.items())), manifest


class RegistryArchiveIndex:
    """Reuse member hashes for verified registry archives."""

    def __init__(self):
        self._entries = {}

    def index(self, content: bytes, directory: str, checksum: str) -> tuple[dict[str, str], bytes]:
        verify_checksum(content, checksum)
        key = directory, checksum
        if key not in self._entries:
            digests, manifest = _index_verified_archive(content, directory)
            self._entries[key] = tuple(digests.items()), manifest
        digests, manifest = self._entries[key]
        return dict(digests), manifest


def _ordinary_file(path: Path):
    if path.is_symlink() or not path.is_file() or path.resolve() != path:
        raise ValueError("Registry source or archive must be a regular file without links")
    return path.open("rb")


def _tree_hashes(root: Path) -> dict[str, str]:
    if root.is_symlink() or not root.is_dir() or root.resolve() != root:
        raise ValueError("Registry source directory must not be a link")

    def fail(error):
        raise error

    files = {}
    for directory, directories, names in os.walk(root, onerror=fail, followlinks=False):
        parent = Path(directory)
        for name in directories:
            path = parent / name
            if path.is_symlink() or path.resolve() != path:
                raise ValueError("Registry source directory contains a link")
        directories[:] = [name for name in directories if name not in _CACHE_MARKERS]
        for name in names:
            if name not in _CACHE_MARKERS:
                path = parent / name
                with _ordinary_file(path) as source:
                    files[path.relative_to(root).as_posix()] = hashlib.file_digest(
                        source, "sha256"
                    ).hexdigest()
    return files


@dataclass(frozen=True)
class RegistrySource:
    crate: Path
    archive: Path
    checksum: str
    files: dict[str, str]

    def _verify_tree(self):
        if _tree_hashes(self.crate) != self.files:
            raise ValueError("Registry source differs from its verified locked archive")

    def reverify(self):
        """Check the previously indexed compressed archive and expanded source again."""
        with _ordinary_file(self.archive) as source:
            _require_checksum(hashlib.file_digest(source, "sha256").hexdigest(), self.checksum)
        self._verify_tree()

    def read(self, name: str) -> bytes:
        with _ordinary_file(self.crate / _relative(name)) as source:
            return source.read()


def inspect_registry_source(
    crate: Path, name: str, version: str, checksum: str, *, archive_index=None
):
    """Verify one locked Cargo source cache entry and return its original package manifest."""
    directory = f"{name}-{version}"
    if crate.name != directory or crate.parent.parent.name != "src":
        raise ValueError("Registry dependency is not in its Cargo source cache")
    # The configured Cargo home can be reached through a user-owned alias.
    # From the registry root onward, source and archive paths must be ordinary.
    root = crate.parents[2]
    registry_root = root.resolve()
    crate = registry_root / crate.relative_to(root)
    archive = registry_root / "cache" / crate.parent.name / f"{directory}.crate"
    with _ordinary_file(archive) as source:
        index = index_archive if archive_index is None else archive_index.index
        digests, manifest_bytes = index(source.read(), directory, checksum)
    manifest = tomllib.loads(manifest_bytes.decode())["package"]
    if (manifest.get("name"), manifest.get("version")) != (name, version):
        raise ValueError("Registry archive package identity differs")
    registry = RegistrySource(crate, archive, checksum, digests)
    registry._verify_tree()
    return registry, manifest


class RegistryInputs:
    """Hold selected registry sources until the publishing caller reverifies them."""

    def __init__(self, archive_index=None):
        self._archive_index = RegistryArchiveIndex() if archive_index is None else archive_index
        self._entries = {}

    def inspect(self, package, record):
        crate = Path(package["manifest_path"]).parent
        name, version = package["name"], package["version"]
        checksum = record.get("checksum", "")
        key = crate, name, version, checksum
        if key not in self._entries:
            self._entries[key] = inspect_registry_source(
                crate, name, version, checksum, archive_index=self._archive_index
            )
        else:
            self._verify_path(crate, self._entries[key][0])
        return self._entries[key]

    def notices(
        self, package, locked_packages, *, include_nested: bool = False
    ) -> tuple[RegistrySource, dict[str, bytes]]:
        """Return a verified registry source and its notices from an exact lock entry."""
        record = locked_package(locked_packages, package)
        if record.get("checksum") is None:
            raise ValueError(
                f"Missing locked checksum for upstream registry package: {package['name']}"
            )
        registry, manifest = self.inspect(package, record)
        files = select_notices(
            registry.files, manifest, registry.read, include_nested=include_nested
        )
        return registry, files

    @staticmethod
    def _verify_path(crate, registry):
        if crate.resolve(strict=True) != registry.crate:
            raise ValueError("Cargo registry source path changed during the build")

    def reverify(self):
        for (crate, *_), (registry, _) in self._entries.items():
            self._verify_path(crate, registry)
            registry.reverify()


def select_notices(
    digests: dict[str, str],
    package: dict,
    read_file: Callable[[str], bytes],
    *,
    include_nested: bool = False,
) -> dict[str, bytes]:
    """Read upstream notices only when their original source hashes still match."""

    def accepted_file(name):
        data = read_file(name)
        if _digest(data) != digests[name]:
            raise ValueError("Registry source differs from its verified locked archive")
        return data

    prefixes = ("license", "licence", "copying", "notice", "copyright")
    names = {
        name
        for name in digests
        if (include_nested or "/" not in name)
        and name.rsplit("/", 1)[-1].lower().startswith(prefixes)
    }
    if name := package.get("license-file"):
        name = _relative(name).as_posix()
        if name not in digests:
            raise ValueError("Upstream license-file is missing from its verified archive")
        names.add(name)
    selected = {name: accepted_file(name) for name in sorted(names)}
    if package["name"] == "libsqlite3-sys":
        header = "sqlite3/sqlite3.h"
        comment = re.match(
            rb"\s*/\*.*?\*/", accepted_file(header) if header in digests else b"", re.S
        )
        if not comment or b"disclaims copyright" not in comment[0]:
            raise ValueError("Missing bundled SQLite upstream disclaimer")
        selected.setdefault("sqlite3/NOTICE.txt", comment[0] + b"\n")
    if any(not data for data in selected.values()):
        raise ValueError("Missing upstream license notices")
    return dict(sorted(selected.items()))
