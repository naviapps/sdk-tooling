"""Read the Rust runtime notice originals and the selected compiler's library notice."""

import hashlib
import json
import os
import re
import stat
import subprocess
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
        if metadata.st_size > limit:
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


def _retained_revision(manifest, version, *, allow_legacy):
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
    if allow_legacy and "provenance" not in manifest and isinstance(manifest.get("compiler"), str):
        return _compiler_report_revision(manifest["compiler"], actual)
    raise ValueError("Retained Rust runtime provenance requires the full Rust release commit")


def read_retained(directory, version=None, *, allow_legacy=False, exact=False):
    """Verify retained originals and return the unmodified provenance bytes without rustc."""
    directory = Path(directory)
    manifest_path = directory / "provenance.json"
    if directory.is_symlink():
        raise ValueError("Rust notice directory must be an ordinary directory")
    if not (manifest_path.exists() or manifest_path.is_symlink()):
        raise ValueError(
            "Missing retained Rust provenance.json; invoke retain_runtime_notices explicitly"
        )
    raw = _read_file(manifest_path, _MAXIMUM_METADATA_BYTES)
    manifest = json.loads(raw, object_pairs_hook=_distinct_fields)
    _retained_revision(manifest, version, allow_legacy=allow_legacy)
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


def compiler_revision(root, version, *, env=None, compiler=None):
    report = _rustc(root, "--version", "--verbose", env=env, compiler=compiler)
    return _compiler_report_revision(report, version)


def library_notice(root, manifest, version, *, env=None, compiler=None, allow_legacy=False):
    """Read the exact standard-library notice installed by the selected rustc."""
    expected = _retained_revision(manifest, version, allow_legacy=allow_legacy)
    recorded = _file_records(manifest)[LIBRARY_NOTICE]
    if compiler_revision(root, version, env=env, compiler=compiler) != expected:
        raise ValueError("Rust compiler differs from the retained notice release and commit")
    sysroot = Path(_rustc(root, "--print", "sysroot", env=env, compiler=compiler).strip())
    if not sysroot.is_absolute() or not sysroot.is_dir():
        raise ValueError("Rust compiler did not report an installed absolute sysroot")
    sysroot = sysroot.resolve(strict=True)
    notice = sysroot / "share/doc/rust" / LIBRARY_NOTICE
    resolved = notice.resolve()
    if not resolved.is_relative_to(sysroot):
        raise ValueError("Rust compiler library notice escapes its installed sysroot")
    if resolved != notice:
        raise ValueError("Rust compiler library notice contains a symlink")
    return verified_notice(_read_file(notice, recorded["bytes"]), manifest, LIBRARY_NOTICE)
