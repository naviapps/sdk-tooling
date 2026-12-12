"""Offline provenance and owned registry notices for selected Cargo FFI graphs.

Package properties expose Cargo descriptors for private build orchestration.
provenance() returns only portable identities and relative file hashes. Registry
notices and explicit maintainer Rust-runtime retention are separate operations;
normal builds validate retained runtime notices without requiring compiler docs.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

_SHA256 = re.compile(r"[a-f0-9]{64}")
_GENERATED = re.compile(r"[A-Za-z0-9_-]+-[0-9][A-Za-z0-9.+-]*")
_SKIP = {".git", ".jj", "target", ".native-build", "Artifacts", "ThirdParty", "__pycache__"}
_RUNTIME = ("LICENSE-APACHE", "LICENSE-MIT", "COPYRIGHT", "COPYRIGHT-library.html")
REGISTRY_NOTICE_INDEX = "registry-notices.json"
REGISTRY_UPSTREAM_INDEX = "registry-upstream-notices.json"
_REGISTRY_UPSTREAM = "RegistryUpstream"


def rustflags(env):
    """Read Cargo's flags without shell unquoting, honoring even empty encoded values."""
    encoded = env.get("CARGO_ENCODED_RUSTFLAGS")
    if encoded is None:
        return env.get("RUSTFLAGS", "").split()
    return encoded.split("\x1f") if encoded else []


def build_script_targets(package):
    return [
        Path(target["src_path"])
        for target in package.get("targets", [])
        if "custom-build" in target.get("kind", [])
    ]


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _relative(name):
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or "\\" in name
        or any(":" in part or part in ("", ".") for part in path.parts)
    ):
        raise RuntimeError("Unsafe relative source or notice path")
    return path


def _open_source(path):
    if path.is_symlink() or not path.is_file():
        raise RuntimeError("Source or notice must be a regular file")
    return path.open("rb")


def _read(path):
    with _open_source(path) as source:
        return source.read()


def _package_identity(package):
    return package["name"], package["version"], package.get("source")


def _lock_index(data):
    records = {}
    for package in tomllib.loads(data.decode()).get("package", []):
        identity = _package_identity(package)
        records[identity] = None if identity in records else package
    return records


def _locked_package(records, package):
    record = records.get(_package_identity(package))
    if record is None:
        raise RuntimeError("Selected dependency has no exact Cargo.lock identity")
    return record


def notice_root(root, relative="ThirdParty"):
    """Select a repository-owned notice tree without crossing links or boundaries."""
    root = Path(root).resolve()
    relative = _relative(str(relative))
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise RuntimeError("Notice directory must not contain a symlink")
    return current


def _file_paths(root, *, exclude=()):
    """Enumerate a source or notice tree without following directory links."""
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError("Source or notice directory must not be a link")
    for directory, names, files in os.walk(root, followlinks=False):
        base = Path(directory)
        for name in list(names):
            if (base / name).is_symlink():
                raise RuntimeError("Source or notice directory contains a link")
            if name in exclude:
                names.remove(name)
        for name in files:
            if name not in exclude:
                yield base / name


def _files(root, *, exclude=()):
    return dict(
        sorted(
            (path.relative_to(root).as_posix(), _read(path))
            for path in _file_paths(root, exclude=exclude)
        )
    )


def _tree_hashes(root, *, exclude=()):
    result = {}
    for path in _file_paths(root, exclude=exclude):
        with _open_source(path) as source:
            result[path.relative_to(root).as_posix()] = hashlib.file_digest(
                source, "sha256"
            ).hexdigest()
    return result


def _hashes(files):
    return {name: _hash(data) for name, data in sorted(files.items())}


def _source_file(path, boundary):
    """Read a build input without following a link inside its source boundary."""
    path, boundary = Path(os.path.abspath(path)), Path(boundary)
    if not path.is_relative_to(boundary):
        raise RuntimeError("Build input escapes its selected source root")
    current = boundary
    for part in path.relative_to(boundary).parts:
        current = current / part
        if current.is_symlink():
            raise RuntimeError("Selected build source contains a link")
    return _read(path)


def _build_metadata_files(package, boundary):
    """Manifests and build scripts only; compiler dep-info owns Rust inputs."""
    crate = Path(package["manifest_path"]).parent
    own_manifest = crate / "Cargo.toml"
    manifest_bytes = _source_file(own_manifest, boundary)
    files = {own_manifest.relative_to(boundary).as_posix(): manifest_bytes}
    for parent in crate.parents:
        if not parent.is_relative_to(boundary):
            break
        path = parent / "Cargo.toml"
        if path.exists() or path.is_symlink():
            files[path.relative_to(boundary).as_posix()] = _source_file(path, boundary)
    manifest = tomllib.loads(manifest_bytes.decode())
    scripts = build_script_targets(package)
    if not scripts:
        build = manifest.get("package", {}).get("build")
        if build is not False:
            path = crate / (build if isinstance(build, str) else "build.rs")
            if isinstance(build, str) or path.exists() or path.is_symlink():
                scripts.append(path)
    for path in scripts:
        path = Path(os.path.abspath(path))
        data = _source_file(path, boundary)
        files[path.relative_to(boundary).as_posix()] = data
    return dict(sorted(files.items()))


def _source(value):
    kind, separator, remote = value.partition("+")
    url = urlsplit(remote)
    if (
        not separator
        or kind not in ("registry", "sparse", "git")
        or url.scheme not in ("https", "http", "ssh")
        or not url.hostname
        or url.password
        or url.username
        and url.scheme != "ssh"
        or any(word in url.query.lower() for word in ("token", "password", "secret"))
    ):
        raise RuntimeError("Dependency source must be a credential-free remote identity")
    return value


def _command(arguments, root, env, *, operation):
    try:
        return subprocess.check_output(
            arguments, cwd=root, env=env, stderr=subprocess.PIPE, timeout=120
        )
    except subprocess.TimeoutExpired:
        failure = "timed out"
    except subprocess.CalledProcessError as error:
        failure = f"exited with status {error.returncode}"
    except OSError:
        failure = "could not start or communicate with the subprocess"
    except subprocess.SubprocessError:
        failure = "subprocess failed"
    # Use only the fixed operation label and avoid retaining child diagnostics.
    raise RuntimeError(
        f"Offline Cargo dependency inspection failed ({operation}): {failure}"
    ) from None


def _archive(path, directory, checksum):
    # Keep the compressed bytes admitted by Cargo.lock so a later read cannot
    # select a different archive. Expanded members contribute only digests.
    content = _read(path)
    if not _SHA256.fullmatch(checksum) or _hash(content) != checksum:
        raise RuntimeError("Registry archive differs from its locked checksum")
    result, manifest = {}, None
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz", stream=True) as archive:
        for member in archive:
            name = _relative(member.name)
            if name.parts[0] != directory:
                raise RuntimeError("Registry archive has an unexpected package root")
            if member.isdir():
                continue
            if not member.isfile() or len(name.parts) < 2:
                raise RuntimeError("Registry archive contains a link or unsupported entry")
            relative = PurePosixPath(*name.parts[1:]).as_posix()
            if relative in result:
                raise RuntimeError("Registry archive contains duplicate source files")
            with archive.extractfile(member) as stream:
                if relative == "Cargo.toml":
                    manifest = stream.read()
                    result[relative] = _hash(manifest)
                else:
                    result[relative] = hashlib.file_digest(stream, "sha256").hexdigest()
    if manifest is None:
        raise RuntimeError("Registry archive has no package manifest")
    return dict(sorted(result.items())), manifest


def _notices(crate, digests, package):
    def accepted_file(name):
        data = _source_file(crate / name, crate)
        if _hash(data) != digests[name]:
            raise RuntimeError("Registry source differs from its verified locked archive")
        return data

    names = {
        name
        for name in digests
        if "/" not in name
        and name.lower().startswith(("license", "copying", "notice", "copyright"))
    }
    if name := package.get("license-file"):
        name = _relative(name).as_posix()
        if name not in digests:
            raise RuntimeError("Upstream license-file is missing from its verified archive")
        names.add(name)
    selected = {name: accepted_file(name) for name in sorted(names)}
    if package["name"] == "libsqlite3-sys":
        header = "sqlite3/sqlite3.h"
        comment = re.match(
            rb"\s*/\*.*?\*/", accepted_file(header) if header in digests else b"", re.S
        )
        if not comment or b"disclaims copyright" not in comment[0]:
            raise RuntimeError("Missing bundled SQLite upstream disclaimer")
        selected["sqlite3/NOTICE.txt"] = comment[0] + b"\n"
    if any(not data for data in selected.values()):
        raise RuntimeError("Missing upstream license notices")
    return dict(sorted(selected.items()))


def _distinct_fields(fields):
    result = dict(fields)
    if len(result) != len(fields):
        raise RuntimeError("Duplicate registry upstream provenance field")
    return result


def _upstream_notices(third_party):
    manifest = third_party / REGISTRY_UPSTREAM_INDEX
    directory = third_party / _REGISTRY_UPSTREAM
    if not manifest.exists() and not manifest.is_symlink():
        if directory.exists() or directory.is_symlink():
            raise RuntimeError("RegistryUpstream requires its ownership manifest")
        return {}
    records = json.loads(_read(manifest), object_pairs_hook=_distinct_fields)
    if not isinstance(records, dict) or not records:
        raise RuntimeError("Invalid registry upstream notice manifest")
    expected, aliases = {}, {}
    for name, record in records.items():
        if (
            not _GENERATED.fullmatch(name)
            or not isinstance(record, dict)
            or record.keys() != {"source", "checksum", "gitSha", "files"}
            or not isinstance(record["files"], dict)
            or not record["files"]
        ):
            raise RuntimeError("Invalid registry upstream notice record")
        for relative, digest in record["files"].items():
            path = _relative(relative)
            if (
                path.as_posix() != relative
                or path.name.casefold() == ".ds_store"
                or path.name.casefold() in (REGISTRY_NOTICE_INDEX, REGISTRY_UPSTREAM_INDEX)
                or any(part.endswith((".", " ")) for part in path.parts)
                or not isinstance(digest, str)
                or not _SHA256.fullmatch(digest)
                or expected.setdefault(relative, digest) != digest
            ):
                raise RuntimeError("Invalid registry upstream notice file owner or hash")
            for entry in (path, *path.parents[:-1]):
                spelling = entry.as_posix()
                if aliases.setdefault(spelling.casefold(), spelling) != spelling:
                    raise RuntimeError("Registry upstream notice paths alias by case")
    files = _files(directory)
    owned_dirs = {parent.as_posix() for name in expected for parent in PurePosixPath(name).parents}
    if (
        _hashes(files) != expected
        or any(not data for data in files.values())
        or any(
            p.is_dir() and p.relative_to(directory).as_posix() not in owned_dirs
            for p in directory.rglob("*")
        )
    ):
        raise RuntimeError("Registry upstream notices differ from their owned paths or hashes")
    return records


def _verify_upstream_notice(crate, digests, locked, record):
    if record["source"] != locked["source"] or record["checksum"] != locked["checksum"]:
        raise RuntimeError("Registry upstream notice does not match its locked crate")
    name = ".cargo_vcs_info.json"
    if name not in digests:
        raise RuntimeError("Registry upstream notice requires archive Git provenance")
    metadata = _source_file(crate / name, crate)
    if _hash(metadata) != digests[name]:
        raise RuntimeError("Registry Git provenance differs from its verified locked archive")
    vcs = json.loads(metadata, object_pairs_hook=_distinct_fields)
    git = vcs.get("git") if isinstance(vcs, dict) else None
    revision = git.get("sha1") if isinstance(git, dict) else None
    if (
        not isinstance(revision, str)
        or not re.fullmatch(r"[a-f0-9]{40}", revision)
        or git.get("dirty", False) is not False
        or revision != record["gitSha"]
    ):
        raise RuntimeError("Registry upstream notice does not match the archive Git revision")


class CargoDependencies:
    """Resolve the union of explicit targets' selected normal/build closures.

    No Cargo build, fetch, Git network command or credential helper is invoked.
    Resolution is fixed at construction; source validation/hashes are refreshed
    on every provenance() or retain_notices() call.
    """

    @classmethod
    def resolver(cls, root, env):
        """Share Cargo metadata across selections in one preparation phase."""
        root, env = Path(root).resolve(), dict(env)
        metadata = {}

        def select(packages, targets):
            return cls(root, packages, targets, env, _metadata=metadata)

        return select

    def __init__(
        self,
        root: Path,
        packages: Sequence[str],
        targets: Sequence[str],
        env: dict,
        *,
        _metadata=None,
    ):
        self.root = Path(root).resolve()
        if isinstance(packages, str) or isinstance(targets, str) or not packages or not targets:
            raise ValueError("Select package names and at least one target")
        self.roots, self.targets = sorted(set(packages)), sorted(set(targets))
        self.env = {
            key: value
            for key, value in env.items()
            if not any(word in key.upper() for word in ("TOKEN", "PASSWORD", "SECRET"))
            and key not in ("SSH_AUTH_SOCK", "GIT_ASKPASS", "SSH_ASKPASS")
        }
        self.env.update(
            CARGO_NET_OFFLINE="true",
            GIT_TERMINAL_PROMPT="0",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
        )
        selected, workspace, features = {}, set(), {}
        target_metadata = {} if _metadata is None else _metadata
        for target in self.targets:
            if target not in target_metadata:
                metadata = json.loads(
                    _command(
                        [
                            "cargo",
                            "metadata",
                            "--locked",
                            "--offline",
                            "--format-version",
                            "1",
                            "--filter-platform",
                            target,
                        ],
                        self.root,
                        self.env,
                        operation="Cargo metadata",
                    )
                )
                if Path(metadata["workspace_root"]).resolve() != self.root:
                    raise RuntimeError("Cargo resolved a different workspace root")
                target_metadata[target] = metadata
            metadata = target_metadata[target]
            descriptors = {p["id"]: p for p in metadata["packages"]}
            members = set(metadata["workspace_members"])
            nodes = {node["id"]: node for node in metadata["resolve"]["nodes"]}
            pending, reached = [], set()
            for name in self.roots:
                roots = [
                    p["id"]
                    for p in descriptors.values()
                    if p["name"] == name and p["id"] in members
                ]
                if len(roots) != 1:
                    raise RuntimeError("Missing unambiguous selected workspace package: " + name)
                pending.extend(roots)
            while pending:
                identity = pending.pop()
                if identity in reached:
                    continue
                reached.add(identity)
                node, package = nodes[identity], descriptors[identity]
                if identity in selected and selected[identity] != package:
                    raise RuntimeError("Cargo package descriptor changed between targets")
                selected[identity] = package
                if identity in members:
                    workspace.add(identity)
                features.setdefault(identity, {})[target] = sorted(node.get("features", []))
                for dependency in node["deps"]:
                    if any(kind["kind"] in (None, "build") for kind in dependency["dep_kinds"]):
                        pending.append(dependency["pkg"])
        order = lambda p: (p["name"], p["version"], p.get("source") or "")
        self.packages = sorted(selected.values(), key=order)
        self.workspace_packages = [p for p in self.packages if p["id"] in workspace]
        self._workspace = workspace
        self._features = features

    def _registry(self, package, record):
        crate = Path(package["manifest_path"]).parent
        directory = package["name"] + "-" + package["version"]
        if crate.name != directory or crate.parent.parent.name != "src":
            raise RuntimeError("Registry dependency is not in its Cargo source cache")
        archive = crate.parents[2] / "cache" / crate.parent.name / (directory + ".crate")
        digests, manifest_bytes = _archive(archive, directory, record.get("checksum", ""))
        if _tree_hashes(crate, exclude={".cargo-checksum.json", ".cargo-ok"}) != digests:
            raise RuntimeError("Registry source differs from its verified locked archive")
        manifest = tomllib.loads(manifest_bytes.decode())["package"]
        if (manifest["name"], manifest["version"]) != (package["name"], package["version"]):
            raise RuntimeError("Registry archive package identity differs")
        return digests, manifest

    def _git(self, package):
        source = _source(package["source"])
        revision = urlsplit(source.partition("+")[2]).fragment
        if not re.fullmatch(r"[a-f0-9]{40}", revision):
            raise RuntimeError("Git dependency requires a full immutable commit SHA")
        crate = Path(package["manifest_path"]).parent
        run = lambda operation, *args: _command(
            ["git", *args], crate, self.env, operation=operation
        )
        identity = run("Git checkout identity", "rev-parse", "--show-toplevel", "--verify", "HEAD")
        location, delimiter, head = identity.decode().rstrip("\r\n").rpartition("\n")
        if not delimiter or head != revision:
            raise RuntimeError("Git dependency differs from its locked revision")
        repository = Path(location.removesuffix("\r")).resolve()
        if not crate.is_relative_to(repository):
            raise RuntimeError("Git dependency differs from its locked revision")
        # Cargo writes one cache-completion marker outside the pinned Git tree.
        # It is not crate source; every other dirty/untracked path still fails.
        status = run(
            "Git worktree status", "status", "--porcelain=v1", "--untracked-files=all", "-z"
        ).split(b"\0")
        if any(entry and entry != b"?? .cargo-ok" for entry in status):
            raise RuntimeError("Git dependency must be clean, including untracked files")
        metadata = _build_metadata_files(package, repository)
        # The selected crate's source inventory and inherited manifests belong
        # to this dependency. Sibling SDKs, tests outside the crate and prebuilt
        # Artifacts are not compiler inputs of this dependency.
        worktree_paths = {
            path.relative_to(repository).as_posix()
            for path in _file_paths(
                crate, exclude=_SKIP | ({".cargo-ok"} if crate == repository else set())
            )
        }
        worktree_paths.update(metadata)
        prefix = PurePosixPath(crate.relative_to(repository).as_posix())
        scope = ("--", prefix.as_posix(), *metadata) if crate != repository else ()
        verified = {}
        git_tree = run(
            "Git source tree",
            "--literal-pathspecs",
            "ls-tree",
            "-rz",
            "--full-tree",
            revision,
            *scope,
        )
        for entry in git_tree.split(b"\0"):
            if not entry:
                continue
            header, name = entry.split(b"\t", 1)
            mode, kind, digest = header.decode().split()
            relative = _relative(name.decode()).as_posix()
            path = PurePosixPath(relative)
            inside = path.is_relative_to(prefix)
            if relative not in metadata and (
                not inside or any(part in _SKIP for part in path.relative_to(prefix).parts)
            ):
                continue
            if kind != "blob" or mode not in ("100644", "100755"):
                raise RuntimeError("Selected Git source contains unsupported links or submodules")
            data = (
                metadata[relative]
                if relative in metadata
                else _source_file(repository / relative, repository)
            )
            blob = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0")
            blob.update(data)
            if blob.hexdigest() != digest:
                raise RuntimeError("Git source bytes differ from the pinned commit")
            verified[relative] = data
        if worktree_paths - verified.keys():
            raise RuntimeError("Git source includes uncommitted build inputs")
        return repository, verified

    def provenance(self):
        """Return {roots, targets, workspaceInputs, packages}; no local absolute paths."""
        return self._dependency_inputs()[0]

    def _dependency_inputs(self):
        workspace = {
            "Cargo.toml": _read(self.root / "Cargo.toml"),
            "Cargo.lock": _read(self.root / "Cargo.lock"),
        }
        locked_packages = _lock_index(workspace["Cargo.lock"])
        for name in (
            "rust-toolchain.toml",
            "rust-toolchain",
            ".cargo/config",
            ".cargo/config.toml",
        ):
            if (self.root / name).exists() or (self.root / name).is_symlink():
                workspace[name] = _read(self.root / name)
        records = []
        remaps = set()
        for package in self.packages:
            source = package.get("source")
            record = {
                "name": package["name"],
                "version": package["version"],
                "features": self._features[package["id"]],
            }
            if package["id"] in self._workspace:
                _locked_package(locked_packages, package)
                crate = Path(package["manifest_path"]).parent
                if not crate.resolve().is_relative_to(self.root) or source is not None:
                    raise RuntimeError("Workspace package escapes the selected root")
                files = _build_metadata_files(package, self.root)
                workspace.update(
                    {
                        name: data
                        for name, data in files.items()
                        if PurePosixPath(name).name == "Cargo.toml"
                    }
                )
                record.update(source="workspace", inputs=_hashes(files))
            elif source and source.startswith(("registry+", "sparse+")):
                _source(source)
                locked = _locked_package(locked_packages, package)
                digests, _ = self._registry(package, locked)
                record.update(source=source, checksum=locked["checksum"], inputs=digests)
                remaps.add(
                    (
                        Path(package["manifest_path"]).parent,
                        "/cargo/registry/" + package["name"] + "-" + package["version"],
                    )
                )
            elif source and source.startswith("git+"):
                _locked_package(locked_packages, package)
                repository, files = self._git(package)
                record.update(source=source, inputs=_hashes(files))
                remaps.add((repository, "/cargo/git/" + source.rsplit("#", 1)[1]))
            else:
                raise RuntimeError("External path patches are not immutable dependencies")
            records.append(record)
        return (
            {
                "roots": self.roots,
                "targets": self.targets,
                "workspaceInputs": _hashes(workspace),
                "packages": records,
            },
            remaps,
        )

    def configure_remaps(self, env):
        """Set stable remaps from the same verified inputs returned as provenance."""
        flags = rustflags(env)
        sysroot = Path(
            _command(
                ["rustc", "--print", "sysroot"],
                self.root,
                self.env,
                operation="Rust compiler sysroot",
            )
            .decode()
            .strip()
        )
        if not sysroot.is_absolute() or not sysroot.is_dir():
            raise RuntimeError("Compiler did not report an installed absolute sysroot")
        provenance, remaps = self._dependency_inputs()
        remaps.update(((self.root, "/workspace"), (sysroot, "/rust-toolchain")))
        for path, label in sorted(
            remaps, key=lambda item: (len(str(item[0])), str(item[0]), item[1])
        ):
            flag = "--remap-path-prefix=" + str(path) + "=" + label
            if flag not in flags:
                flags.append(flag)
        env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(flags)
        return provenance

    def registry_notices(self, *, notice_directory="ThirdParty"):
        """Read verified notices without mutating the SDK or source caches.

        Return directory -> {source, checksum, files}, with relative file names
        and original bytes for archive-owned files. Validate manually retained
        upstream notices for selected crates whose archives lack notice bodies.
        """
        result = {}
        upstream = _upstream_notices(notice_root(self.root, notice_directory))
        packages = [
            package
            for package in self.packages
            if (package.get("source") or "").startswith(("registry+", "sparse+"))
        ]
        locked_packages = _lock_index(_read(self.root / "Cargo.lock")) if packages else {}
        selected = set()
        for package in packages:
            _source(package["source"])
            locked = _locked_package(locked_packages, package)
            digests, manifest = self._registry(package, locked)
            name = package["name"] + "-" + package["version"]
            if not _GENERATED.fullmatch(name):
                raise RuntimeError("Invalid generated registry notice directory")
            if name in selected:
                raise RuntimeError("Registry notice directory has conflicting package sources")
            selected.add(name)
            crate = Path(package["manifest_path"]).parent
            files = _notices(crate, digests, manifest)
            retained = upstream.pop(name, None)
            if not files:
                if retained is None:
                    raise RuntimeError(f"Missing upstream license notices for {name}")
                _verify_upstream_notice(crate, digests, locked, retained)
                continue
            if retained is not None:
                raise RuntimeError(f"Registry archive already contains license notices for {name}")
            result[name] = {
                "source": package["source"],
                "checksum": locked["checksum"],
                "files": files,
            }
        if upstream:
            raise RuntimeError("Registry upstream notices name crates outside the selected graph")
        return dict(sorted(result.items()))

    def retain_notices(self, *, notice_directory="ThirdParty"):
        """Retain verified registry licenses only; preserve all manual/Rust notices.

        Return the sorted registry ownership records with a UTF-8/LF index on all
        hosts; upstream notice bytes are never normalized. Existing generated material
        must still match its recorded file hashes before any replacement or prune.
        Publication rolls back individual owned
        directories on failure; ThirdParty itself is never replaced.
        """
        selected = self.registry_notices(notice_directory=notice_directory)
        current = [
            {
                "directory": name,
                "source": record["source"],
                "checksum": record["checksum"],
                "files": _hashes(record["files"]),
            }
            for name, record in selected.items()
        ]
        third_party = notice_root(self.root, notice_directory)
        manifest = third_party / REGISTRY_NOTICE_INDEX
        previous_index = _read(manifest) if manifest.exists() or manifest.is_symlink() else None
        previous = json.loads(previous_index) if previous_index is not None else []
        if not isinstance(previous, list):
            raise RuntimeError("Invalid registry notice ownership manifest")
        owned = set()
        complete = True
        for record in previous:
            if not isinstance(record, dict):
                raise RuntimeError("Invalid generated notice ownership record")
            name = record.get("directory", "")
            if (
                not _GENERATED.fullmatch(name)
                or name in owned
                or not _SHA256.fullmatch(record.get("checksum", ""))
            ):
                raise RuntimeError("Invalid generated notice directory or checksum")
            if not record.get("source", "").startswith(("registry+", "sparse+")):
                raise RuntimeError("Invalid generated notice source")
            _source(record["source"])
            expected = record.get("files")
            if (
                not isinstance(expected, dict)
                or not expected
                or any(
                    not isinstance(value, str) or not _SHA256.fullmatch(value)
                    for value in expected.values()
                )
                or any(
                    not isinstance(key, str) or _relative(key).as_posix() != key for key in expected
                )
            ):
                raise RuntimeError("Invalid generated notice file hashes")
            owned.add(name)
            path = third_party / name
            if not path.exists() and not path.is_symlink():
                complete = False
                continue
            if _tree_hashes(path) != expected:
                raise RuntimeError("Generated notice ownership changed; preserving existing files")
            allowed_dirs = {
                parent.as_posix()
                for key in expected
                for parent in PurePosixPath(key).parents
                if str(parent) != "."
            }
            if any(
                p.relative_to(path).as_posix() not in allowed_dirs
                for p in path.rglob("*")
                if p.is_dir()
            ):
                raise RuntimeError("Generated notice directory contains unowned directories")
        for name in selected:
            if (
                (third_party / name).exists() or (third_party / name).is_symlink()
            ) and name not in owned:
                raise RuntimeError("Refusing to replace manual upstream notices")
        index = (json.dumps(current, indent=2, sort_keys=True) + "\n").encode("utf-8")
        if complete and previous_index == index:
            return current

        third_party.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=".cargo-notices-", dir=third_party))
        recovery_required = False
        try:
            for name, record in selected.items():
                for relative, data in record["files"].items():
                    output = stage / "new" / name / relative
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(data)
            staged_manifest = stage / REGISTRY_NOTICE_INDEX
            staged_manifest.write_bytes(index)
            backups, installed = [], []
            try:
                for name in sorted(owned | selected.keys()):
                    destination = third_party / name
                    if destination.exists():
                        backup = stage / "previous" / name
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        backups.append((backup, destination))
                        os.replace(destination, backup)
                    if name in selected:
                        staged = stage / "new" / name
                        installed.append((staged, destination))
                        os.replace(staged, destination)
                os.replace(staged_manifest, manifest)
            except BaseException:
                # A signal can arrive after rename succeeds but before Python
                # returns from it. The index rename commits the complete tree.
                if not staged_manifest.exists():
                    raise
                try:
                    for staged, destination in reversed(installed):
                        if not staged.exists():
                            shutil.rmtree(destination)
                    for backup, destination in reversed(backups):
                        if backup.exists():
                            os.replace(backup, destination)
                except BaseException as rollback_error:
                    recovery_required = True
                    raise RuntimeError(
                        f"Notice rollback incomplete; retained recovery directory: {stage}"
                    ) from rollback_error
                raise
        finally:
            if not recovery_required:
                shutil.rmtree(stage)
        return current


def _runtime_pin(root):
    pinned = tomllib.loads(_read(root / "rust-toolchain.toml").decode())["toolchain"]["channel"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", pinned):
        raise RuntimeError("Rust runtime retention requires an exact pinned release version")
    return pinned


def _runtime_destination(root, notice_directory):
    destination = notice_root(root, notice_directory) / "Rust"
    if destination.is_symlink():
        raise RuntimeError("Rust runtime notice directory must not be a symlink")
    return destination


def runtime_notices(root: Path, env: dict, *, notice_directory="ThirdParty"):
    """Validate retained files/version only; no compiler, docs, source or network.

    Existing legacy provenance is accepted if its version and all four byte/hash
    records match. This does not claim that an upstream source was revalidated.
    Provision missing notices explicitly with retain_runtime_notices().
    """
    root = Path(root)
    pinned = _runtime_pin(root)
    destination = _runtime_destination(root, notice_directory)
    if not (destination / "provenance.json").exists():
        raise RuntimeError(
            "Missing retained Rust provenance.json; invoke retain_runtime_notices explicitly"
        )
    manifest = json.loads(_read(destination / "provenance.json"))
    if manifest.get("version") != pinned or set(manifest.get("files", {})) != set(_RUNTIME):
        raise RuntimeError("Retained Rust runtime provenance differs from the pinned compiler")
    files = {}
    for name in _RUNTIME:
        data = _read(destination / name)
        record = {"bytes": len(data), "sha256": _hash(data)}
        if not data or manifest["files"][name] != record:
            raise RuntimeError("Rust runtime notice differs from retained provenance")
        files[name] = record
    return {"version": pinned, "files": files}


def _runtime_source(source, pinned):
    """Read one explicitly selected public source, never another SDK's copy."""
    base = Path(source)
    if base.name.lower() == "rust" and base.parent.name.lower() == "thirdparty":
        raise RuntimeError("Another SDK's retained Rust notices are not an upstream source")
    if base.is_symlink() or not base.is_dir():
        raise RuntimeError("Explicit Rust notice source must be a real directory")
    manifest_path = base / "provenance.json"
    if manifest_path.exists() or manifest_path.is_symlink():
        raw = _read(manifest_path)
        manifest = json.loads(raw)
        origin = manifest.get("provenance", {})
        if manifest.get("version") != pinned:
            raise RuntimeError("Explicit Rust notice source version differs from the SDK pin")
        if (
            origin.get("repository")
            not in (
                "rust-lang/rust",
                "https://github.com/rust-lang/rust",
                "https://github.com/rust-lang/rust.git",
            )
            or not re.fullmatch(r"[a-f0-9]{40}", origin.get("revision", ""))
            or set(manifest.get("files", {})) != set(_RUNTIME)
        ):
            raise RuntimeError(
                "Explicit Rust notice source lacks public Rust revision/hash provenance"
            )
        proof = {
            "kind": "public-source-manifest",
            "repository": "https://github.com/rust-lang/rust",
            "revision": origin["revision"],
            "sourceManifestSHA256": _hash(raw),
        }
        if "sourceArchiveURL" in origin or "sourceArchiveSHA256" in origin:
            url = urlsplit(origin.get("sourceArchiveURL", ""))
            checksum = origin.get("sourceArchiveSHA256", "")
            if (
                url.scheme != "https"
                or url.netloc != "static.rust-lang.org"
                or url.query
                or url.fragment
                or not url.path.startswith("/dist/")
                or pinned not in url.path
                or not _SHA256.fullmatch(checksum)
            ):
                raise RuntimeError(
                    "Explicit Rust archive provenance differs from the pinned public source"
                )
            proof.update(sourceArchiveURL=origin["sourceArchiveURL"], sourceArchiveSHA256=checksum)
        files = {}
        for name in _RUNTIME:
            record = manifest["files"][name]
            relative = _relative(record.get("path", name)).as_posix()
            path = base / relative
            # Resolve directory links too; even an explicit manifest cannot
            # borrow notice bytes from outside its selected source tree.
            if not path.resolve().is_relative_to(base.resolve()):
                raise RuntimeError("Rust source notice path escapes its selected tree")
            data = _read(path)
            if not data or record.get("bytes") != len(data) or record.get("sha256") != _hash(data):
                raise RuntimeError("Rust source notice differs from its explicit provenance")
            files[name] = data
        return files, proof

    # Public Rust release source/distribution trees carry their own version
    # and full commit stamp. No Git checkout operation or network is needed.
    stamp = base / "version" if (base / "version").exists() else base / "src/version"
    stamp_bytes = _read(stamp)
    version = stamp_bytes.decode().strip().split()
    if not version or version[0] != pinned:
        raise RuntimeError("Explicit Rust source tree version differs from the SDK pin")
    revision = _read(base / "git-commit-hash").decode().strip()
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise RuntimeError("Rust source tree requires its full release commit stamp")
    proof = {
        "kind": "public-release-tree",
        "repository": "https://github.com/rust-lang/rust",
        "revision": revision,
        "versionFile": stamp.relative_to(base).as_posix(),
        "versionFileSHA256": _hash(stamp_bytes),
    }
    docs = base / "share/doc/rust"

    files, paths = {}, {}
    for name in _RUNTIME:
        path = base / name if (base / name).exists() else docs / name
        if not path.is_file():
            raise RuntimeError(
                "Pinned Rust notice source is incomplete ("
                + name
                + "); supply a complete verified public source"
            )
        if not path.resolve().is_relative_to(base.resolve()):
            raise RuntimeError("Rust source notice path escapes its selected tree")
        data = _read(path)
        if not data:
            raise RuntimeError("Pinned Rust source contains an empty notice: " + name)
        files[name] = data
        paths[name] = path.relative_to(base).as_posix()
    proof["sourceFiles"] = paths
    return files, proof


def retain_runtime_notices(root: Path, env: dict, source=None, *, notice_directory="ThirdParty"):
    """Explicit maintainer retention; normal builds must call runtime_notices().

    Pass a verified upstream source as a Path or via SDK_TOOLING_RUST_NOTICE_SOURCE.
    Release trees require version (or src/version), git-commit-hash and all four
    static notices. A prepared source manifest records version, public Rust
    repository/revision and per-file bytes/sha256 (optional relative path).

    With no source, validate previously retained notices. When a source is
    supplied, require its bytes to match any already retained notices. Return
    the new manifest or the retained-file proof.
    """
    root = Path(root).resolve()
    pinned = _runtime_pin(root)
    destination = _runtime_destination(root, notice_directory)
    manifest_path = destination / "provenance.json"
    supplied = source if source is not None else env.get("SDK_TOOLING_RUST_NOTICE_SOURCE")
    retained = None
    if manifest_path.exists() or manifest_path.is_symlink():
        retained = runtime_notices(root, env, notice_directory=notice_directory)
        retained["provenance"] = {
            "kind": "retained-manifest",
            "manifestSHA256": _hash(_read(manifest_path)),
        }
        if supplied is None:
            return retained
    if supplied is None:
        raise RuntimeError("Supply a verified public Rust notice source for initial retention")
    files, proof = _runtime_source(supplied, pinned)
    records = {name: {"bytes": len(data), "sha256": _hash(data)} for name, data in files.items()}
    if retained is not None:
        if records != retained["files"]:
            raise RuntimeError(
                "Explicit Rust source differs from already retained notice hashes; no upgrade performed"
            )
        return retained

    # Legacy SDKs may have original notices but no manifest. Adopt only equal
    # bytes, preserve unrelated/manual files and never replace the Rust tree.
    if destination.exists():
        _files(destination)
    for name, data in files.items():
        path = destination / name
        if (path.exists() or path.is_symlink()) and _read(path) != data:
            raise RuntimeError(
                "Existing Rust notice differs from selected pinned source; preserving originals"
            )
    manifest = {
        "schemaVersion": 1,
        "component": "Rust runtime and standard library",
        "version": pinned,
        "provenance": proof,
        "files": records,
    }
    third_party = destination.parent
    third_party.mkdir(parents=True, exist_ok=True)
    created_directory = not destination.exists()
    destination.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".rust-notices-", dir=third_party) as temporary:
        stage, published = Path(temporary), []
        payload = {
            **files,
            "provenance.json": (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(),
        }
        try:
            for name, data in payload.items():
                staged, target = stage / name, destination / name
                staged.write_bytes(data)
                if target.exists() and name != "provenance.json":
                    if _read(target) != data:
                        raise RuntimeError("Rust notices changed during retention")
                    continue
                published.append((staged, target))
                os.link(staged, target)  # Exclusive atomic creation, no overwrites.
        except BaseException:
            for staged, target in reversed(published):
                try:
                    linked = os.path.samestat(target.lstat(), staged.stat())
                except FileNotFoundError:
                    continue
                if not linked:
                    continue
                # A signal may arrive after link succeeds. Provenance is linked
                # last and commits the complete set, even if the call did not return.
                if target == manifest_path:
                    break
                target.unlink()
            if created_directory and not any(destination.iterdir()):
                destination.rmdir()
            raise
    runtime_notices(root, env, notice_directory=notice_directory)
    return manifest
