"""Index a locked Cargo archive and select original upstream license notices."""

import hashlib
import io
import re
import tarfile
from collections.abc import Callable
from pathlib import PurePosixPath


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
    if not isinstance(checksum, str) or not re.fullmatch(r"[a-f0-9]{64}", checksum):
        raise ValueError("Registry archive requires a locked checksum")
    if _digest(content) != checksum:
        raise ValueError("Registry archive differs from its locked checksum")


def index_archive(content: bytes, directory: str, checksum: str) -> tuple[dict[str, str], bytes]:
    """Return hashes of regular archive members and the original Cargo manifest."""
    verify_checksum(content, checksum)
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


def select_notices(
    digests: dict[str, str], package: dict, read_file: Callable[[str], bytes]
) -> dict[str, bytes]:
    """Read upstream notices only when their original source hashes still match."""

    def accepted_file(name):
        data = read_file(name)
        if _digest(data) != digests[name]:
            raise ValueError("Registry source differs from its verified locked archive")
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
        selected["sqlite3/NOTICE.txt"] = comment[0] + b"\n"
    if any(not data for data in selected.values()):
        raise ValueError("Missing upstream license notices")
    return dict(sorted(selected.items()))
