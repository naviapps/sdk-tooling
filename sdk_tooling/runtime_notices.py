"""Verify Rust runtime notices from public sources and the selected compiler."""

import hashlib
import json
import os
import re
import stat
import subprocess
import tomllib
from pathlib import Path, PurePosixPath
from typing import NamedTuple
from urllib.parse import urlsplit

LIBRARY_NOTICE = "COPYRIGHT-library.html"
ORIGINALS = ("LICENSE-APACHE", "LICENSE-MIT", "COPYRIGHT")
RUNTIME_NOTICES = (*ORIGINALS, LIBRARY_NOTICE)
RUST_REPOSITORY = "https://github.com/rust-lang/rust"
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_REVISION = re.compile(r"[a-f0-9]{40}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_MAXIMUM_METADATA_BYTES = 1024 * 1024


class RustCompiler(NamedTuple):
    banner: str
    version: str
    revision: str
    sysroot: Path
    report: str = ""


def _read_file(path, limit):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Source or notice must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags)
    except (FileNotFoundError, IsADirectoryError) as error:
        raise ValueError("Source or notice must be a regular file") from error
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        reparse_point = (
            getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
        if not stat.S_ISREG(metadata.st_mode) or reparse_point:
            raise ValueError("Source or notice must be a regular file")
        if limit is not None and metadata.st_size > limit:
            raise ValueError("Source or notice exceeds its size limit")
        data = stream.read(metadata.st_size + 1)
        if len(data) != metadata.st_size:
            raise ValueError("Source or notice changed while reading")
        return data


def _distinct_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate Rust notice manifest field")
    return fields


def _version(value):
    return isinstance(value, str) and _VERSION.fullmatch(value)


def rust_pin(root):
    """Read the exact stable Rust release declared by the consumer."""
    data = _read_file(Path(root) / "rust-toolchain.toml", _MAXIMUM_METADATA_BYTES)
    toolchain = tomllib.loads(data.decode()).get("toolchain")
    version = toolchain.get("channel") if isinstance(toolchain, dict) else None
    if not _version(version):
        raise ValueError("Rust runtime retention requires an exact pinned release version")
    return version


def notice_record(data):
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def verified_notice(data, manifest, name):
    if manifest["files"][name] != notice_record(data):
        raise ValueError("Rust runtime notice differs from retained provenance")
    return data


def _file_records(manifest):
    records = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(records, dict) or records.keys() != set(RUNTIME_NOTICES):
        raise ValueError("Rust runtime notice provenance must cover the complete original set")
    for record in records.values():
        if (
            not isinstance(record, dict)
            or record.keys() != {"bytes", "sha256"}
            or type(record["bytes"]) is not int
            or record["bytes"] <= 0
            or not isinstance(record["sha256"], str)
            or not _SHA256.fullmatch(record["sha256"])
        ):
            raise ValueError("Invalid Rust runtime notice provenance record")
    return records


def _verify_directory(directory):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Rust notice directory must be an ordinary directory")


def _source_file(directory, name, *, limit=None):
    if not isinstance(name, str):
        raise ValueError("Unsafe relative source or notice path")
    relative = PurePosixPath(name)
    if (
        not relative.parts
        or relative.is_absolute()
        or "\\" in name
        or any(part == ".." or ":" in part for part in relative.parts)
    ):
        raise ValueError("Unsafe relative source or notice path")
    path = directory.joinpath(*relative.parts)
    if not path.resolve().is_relative_to(directory):
        raise ValueError("Rust source notice path escapes its selected tree")
    return _read_file(path, limit)


def _public_manifest(directory, pinned):
    raw = _source_file(directory, "provenance.json", limit=_MAXIMUM_METADATA_BYTES)
    manifest = json.loads(raw, object_pairs_hook=_distinct_fields)
    if not isinstance(manifest, dict) or manifest.get("version") != pinned:
        raise ValueError("Explicit Rust notice source version differs from the SDK pin")
    origin = manifest.get("provenance")
    records = manifest.get("files")
    if (
        not isinstance(origin, dict)
        or origin.get("repository")
        not in ("rust-lang/rust", RUST_REPOSITORY, RUST_REPOSITORY + ".git")
        or not isinstance(origin.get("revision"), str)
        or not _REVISION.fullmatch(origin["revision"])
        or not isinstance(records, dict)
        or records.keys() != set(RUNTIME_NOTICES)
    ):
        raise ValueError("Explicit Rust notice source lacks public Rust revision/hash provenance")
    proof = {
        "kind": "public-source-manifest",
        "repository": RUST_REPOSITORY,
        "revision": origin["revision"],
        "sourceManifestSHA256": notice_record(raw)["sha256"],
    }
    if "sourceArchiveURL" in origin or "sourceArchiveSHA256" in origin:
        archive = origin.get("sourceArchiveURL")
        checksum = origin.get("sourceArchiveSHA256")
        url = urlsplit(archive) if isinstance(archive, str) else None
        if (
            url is None
            or url.scheme != "https"
            or url.netloc != "static.rust-lang.org"
            or url.query
            or url.fragment
            or not url.path.startswith("/dist/")
            or pinned not in url.path
            or not isinstance(checksum, str)
            or not _SHA256.fullmatch(checksum)
        ):
            raise ValueError(
                "Explicit Rust archive provenance differs from the pinned public source"
            )
        proof.update(sourceArchiveURL=archive, sourceArchiveSHA256=checksum)
    files = {}
    for name, record in records.items():
        if not isinstance(record, dict):
            raise ValueError("Rust source notice differs from its explicit provenance")
        data = _source_file(directory, record.get("path", name))
        if (
            not data
            or record.get("bytes") != len(data)
            or record.get("sha256") != notice_record(data)["sha256"]
        ):
            raise ValueError("Rust source notice differs from its explicit provenance")
        files[name] = data
    return files, proof


def _release_tree(directory, pinned):
    stamp = "version" if (directory / "version").exists() else "src/version"
    stamp_bytes = _source_file(directory, stamp, limit=_MAXIMUM_METADATA_BYTES)
    version = stamp_bytes.decode().strip().split()
    if not version or version[0] != pinned:
        raise ValueError("Explicit Rust source tree version differs from the SDK pin")
    revision = (
        _source_file(directory, "git-commit-hash", limit=_MAXIMUM_METADATA_BYTES).decode().strip()
    )
    if not _REVISION.fullmatch(revision):
        raise ValueError("Rust source tree requires its full release commit stamp")
    files, paths = {}, {}
    for name in RUNTIME_NOTICES:
        relative = name if (directory / name).exists() else f"share/doc/rust/{name}"
        if not (directory / relative).is_file():
            raise ValueError(
                f"Pinned Rust notice source is incomplete ({name}); supply a complete verified public source"
            )
        data = _source_file(directory, relative)
        if not data:
            raise ValueError("Pinned Rust source contains an empty notice: " + name)
        files[name] = data
        paths[name] = relative
    return files, {
        "kind": "public-release-tree",
        "repository": RUST_REPOSITORY,
        "revision": revision,
        "versionFile": stamp,
        "versionFileSHA256": notice_record(stamp_bytes)["sha256"],
        "sourceFiles": paths,
    }


def source_manifest(source, version):
    """Verify an explicit Rust source and return its retained manifest and notice bytes."""
    directory = Path(source)
    if directory.name.lower() == "rust" and directory.parent.name.lower() == "thirdparty":
        raise ValueError("Another SDK's retained Rust notices are not an upstream source")
    _verify_directory(directory)
    directory = directory.resolve(strict=True)
    manifest = directory / "provenance.json"
    files, proof = (
        _public_manifest(directory, version)
        if manifest.exists() or manifest.is_symlink()
        else _release_tree(directory, version)
    )
    return {
        "schemaVersion": 1,
        "component": "Rust runtime and standard library",
        "version": version,
        "provenance": proof,
        "files": {name: notice_record(data) for name, data in files.items()},
    }, files


def read_files(directory, manifest, names):
    """Read original files beneath a selected notice directory."""
    directory = Path(directory)
    _verify_directory(directory)
    records = _file_records(manifest)
    return {
        name: verified_notice(_read_file(directory / name, records[name]["bytes"]), manifest, name)
        for name in names
    }


def _compiler_report_revision(report, version):
    fields = {"release": [], "commit-hash": []}
    for line in report.splitlines():
        field, separator, value = line.partition(": ")
        if separator and field in fields:
            fields[field].append(value)
    revisions = fields["commit-hash"]
    if (
        fields["release"] != [version]
        or len(revisions) != 1
        or not _REVISION.fullmatch(revisions[0])
    ):
        raise ValueError("Rust compiler differs from the retained notice release and commit")
    return revisions[0]


def _retained_revision(manifest, version):
    actual = manifest.get("version") if isinstance(manifest, dict) else None
    if not _version(actual) or (version is not None and actual != version):
        raise ValueError("Retained Rust runtime provenance differs from the pinned compiler")
    origin = manifest.get("provenance")
    if isinstance(origin, dict):
        revision = origin.get("revision")
        if (
            origin.get("repository") == RUST_REPOSITORY
            and isinstance(revision, str)
            and _REVISION.fullmatch(revision)
        ):
            return revision
    raise ValueError("Retained Rust runtime provenance requires the full Rust release commit")


def read_provenance(manifest_path, version=None):
    """Validate a selected runtime provenance and return it with its original bytes."""
    manifest_path = Path(manifest_path)
    _verify_directory(manifest_path.parent)
    raw = _read_file(manifest_path, _MAXIMUM_METADATA_BYTES)
    manifest = json.loads(raw, object_pairs_hook=_distinct_fields)
    _retained_revision(manifest, version)
    _file_records(manifest)
    return manifest, raw


def read_retained(directory, version=None, *, exact=False):
    """Verify retained originals and return the unmodified provenance bytes without rustc."""
    directory = Path(directory)
    manifest_path = directory / "provenance.json"
    if directory.is_symlink():
        raise ValueError("Rust notice directory must be an ordinary directory")
    if not (manifest_path.exists() or manifest_path.is_symlink()):
        raise ValueError(
            "Missing retained Rust provenance.json; invoke retain_runtime_notices explicitly"
        )
    manifest, raw = read_provenance(manifest_path, version)
    files = read_files(directory, manifest, ORIGINALS)
    files["provenance.json"] = raw
    if exact and {path.name for path in directory.iterdir()} != files.keys():
        raise ValueError("Rust notice directory contains an unowned path")
    return manifest, files


def _rustc(root, *arguments, env, compiler):
    env = dict(
        os.environ if env is None else env, RUSTUP_AUTO_INSTALL="0", CARGO_NET_OFFLINE="true"
    )
    compiler = compiler or env.get("RUSTC") or env.get("CARGO_BUILD_RUSTC") or "rustc"
    try:
        return subprocess.check_output(
            [compiler, *arguments], cwd=root, env=env, stderr=subprocess.PIPE, timeout=30
        ).decode()
    except (OSError, subprocess.SubprocessError):
        raise ValueError(
            "The selected Rust compiler could not provide its notice provenance"
        ) from None


def library_notice(root, manifest, version, *, env=None, compiler=None):
    """Read the exact standard-library notice installed by the selected rustc."""
    return library_notice_with_compiler(root, manifest, version, env=env, compiler=compiler)[0]


def library_notice_with_compiler(root, manifest, version, *, env=None, compiler=None):
    """Read the installed notice and the compiler identity that verifies it."""
    expected = _retained_revision(manifest, version)
    recorded = _file_records(manifest)[LIBRARY_NOTICE]
    report = _rustc(root, "--version", "--verbose", env=env, compiler=compiler)
    report = report.replace("\r\n", "\n").replace("\r", "\n")
    revision = _compiler_report_revision(report, version)
    if revision != expected:
        raise ValueError("Rust compiler differs from the retained notice release and commit")
    sysroot = Path(_rustc(root, "--print", "sysroot", env=env, compiler=compiler).strip())
    if not sysroot.is_absolute() or not sysroot.is_dir():
        raise ValueError("Rust compiler did not report an installed absolute sysroot")
    installed_sysroot = sysroot.resolve(strict=True)
    notice = installed_sysroot / "share/doc/rust" / LIBRARY_NOTICE
    resolved = notice.resolve()
    if not resolved.is_relative_to(installed_sysroot):
        raise ValueError("Rust compiler library notice escapes its installed sysroot")
    if resolved != notice:
        raise ValueError("Rust compiler library notice contains a symlink")
    data = verified_notice(_read_file(notice, recorded["bytes"]), manifest, LIBRARY_NOTICE)
    return data, RustCompiler(report.strip().splitlines()[0], version, revision, sysroot, report)


def notice_files(root, directory, *, env=None, compiler=None, exact=False):
    """Return retained originals and the verified installed standard-library notice."""
    version = rust_pin(root)
    manifest, files = read_retained(directory, version, exact=exact)
    return files | {
        LIBRARY_NOTICE: library_notice(root, manifest, version, env=env, compiler=compiler)
    }
