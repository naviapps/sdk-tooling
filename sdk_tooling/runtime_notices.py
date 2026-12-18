"""Read pinned Rust notice provenance during framework replay."""

import hashlib
import json
import os
import re
import stat
import tomllib
from pathlib import Path

LIBRARY_NOTICE = "COPYRIGHT-library.html"
ORIGINALS = ("LICENSE-APACHE", "LICENSE-MIT", "COPYRIGHT")
RUNTIME_NOTICES = (*ORIGINALS, LIBRARY_NOTICE)
RUST_REPOSITORY = "https://github.com/rust-lang/rust"
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_REVISION = re.compile(r"[a-f0-9]{40}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_MAXIMUM_METADATA_BYTES = 1024 * 1024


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


def read_provenance(manifest_path, version=None):
    """Validate a selected runtime provenance and return it with its original bytes."""
    manifest_path = Path(manifest_path)
    _verify_directory(manifest_path.parent)
    raw = _read_file(manifest_path, _MAXIMUM_METADATA_BYTES)
    manifest = json.loads(raw, object_pairs_hook=_distinct_fields)
    actual = manifest.get("version") if isinstance(manifest, dict) else None
    if not _version(actual) or (version is not None and actual != version):
        raise ValueError("Retained Rust runtime provenance differs from the pinned compiler")
    origin = manifest.get("provenance")
    revision = origin.get("revision") if isinstance(origin, dict) else None
    if (
        not isinstance(revision, str)
        or not _REVISION.fullmatch(revision)
        or origin.get("repository") != RUST_REPOSITORY
    ):
        raise ValueError("Retained Rust runtime provenance requires the full Rust release commit")
    _file_records(manifest)
    return manifest, raw
