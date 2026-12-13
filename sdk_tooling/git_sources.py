"""Verify selected Cargo Git source files against one pinned checkout."""

import hashlib
import os
import re
import stat
from pathlib import Path, PurePosixPath

_CARGO_MARKER = PurePosixPath(".cargo-ok")


def _relative(name):
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or any(character in name for character in "\\:\0")
        or path.as_posix() != name
    ):
        raise ValueError("Unsafe relative Git source path")
    return path


def _ordinary_file(repository, relative, *, missing_ok=False):
    target = repository / relative
    path = repository
    for part in relative.parts:
        path /= part
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            if missing_ok:
                return None
            raise ValueError("Selected Git source must be a regular file") from None
        if _is_link(metadata):
            raise ValueError("Selected Git source contains a link")
        if path != target and not stat.S_ISDIR(metadata.st_mode):
            raise ValueError("Selected Git source must have ordinary parent directories")
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("Selected Git source must be a regular file")
    return path


def _is_link(metadata):
    return (
        stat.S_ISLNK(metadata.st_mode)
        or (getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT) != 0
    )


def _raise(error):
    raise error


def _worktree_paths(crate, repository, omit):
    for directory, subdirectories, files in os.walk(crate, onerror=_raise, followlinks=False):
        directory = Path(directory)
        subdirectories[:] = [name for name in subdirectories if name not in omit]
        for name in subdirectories:
            if _is_link((directory / name).lstat()):
                raise ValueError("Git source directory contains a link")
        for name in files:
            if name not in omit:
                relative = PurePosixPath((directory / name).relative_to(repository).as_posix())
                if relative != _CARGO_MARKER:
                    yield relative


def pinned_checkout_root(identity: bytes, revision: str) -> Path | None:
    """Resolve the repository root only if Git reports the selected revision."""
    location, separator, head = identity.decode().rstrip("\r\n").rpartition("\n")
    if location and separator and head == revision:
        return Path(location.removesuffix("\r")).resolve(strict=True)
    return None


def verify_checkout(
    crate: Path, revision: str, git, *, extra_paths, omit=()
) -> tuple[Path, dict[str, bytes]]:
    """Return the checkout root and verified bytes for the crate and selected extra paths.

    The caller supplies an isolated ``git(operation, *args)`` in the crate directory,
    and ``extra_paths(repository)`` selects additional repository-relative file names.
    Extra paths are optional unless the caller requires them in the returned inventory.
    """
    if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Git dependency requires a full immutable commit SHA")
    identity = git("Git checkout identity", "rev-parse", "--show-toplevel", "--verify", "HEAD")
    repository = pinned_checkout_root(identity, revision)
    if (
        repository is None
        or not crate.is_relative_to(repository)
        or crate.resolve(strict=True) != crate
    ):
        raise ValueError("Git dependency differs from its locked revision")

    status = git("Git worktree status", "status", "--porcelain=v1", "--untracked-files=all", "-z")
    # Only Cargo's untracked root completion marker is outside the source inventory.
    if any(entry and entry != b"?? .cargo-ok" for entry in status.split(b"\0")):
        raise ValueError("Git dependency must be clean, including untracked files")

    extras = {_relative(name) for name in extra_paths(repository)}
    prefix = PurePosixPath(crate.relative_to(repository).as_posix())
    omit = {".git", *omit}
    worktree_paths = set(_worktree_paths(crate, repository, omit))
    scope = ("--", prefix.as_posix(), *sorted(path.as_posix() for path in extras))
    tree = git(
        "Git source tree",
        "--literal-pathspecs",
        "ls-tree",
        "-rz",
        "--full-tree",
        revision,
        *(scope if crate != repository else ()),
    )
    verified = {}
    for entry in filter(None, tree.split(b"\0")):
        header, name = entry.split(b"\t", 1)
        mode, kind, digest = header.split()
        relative = _relative(name.decode())
        if relative not in extras and (
            not relative.is_relative_to(prefix)
            or omit.intersection(relative.relative_to(prefix).parts)
        ):
            continue
        if kind != b"blob" or mode not in {b"100644", b"100755"}:
            raise ValueError("Selected Git source contains unsupported links or submodules")
        data = _ordinary_file(repository, relative).read_bytes()
        blob = hashlib.sha1(f"blob {len(data)}\0".encode("ascii"))
        blob.update(data)
        if blob.hexdigest().encode("ascii") != digest:
            raise ValueError("Git source bytes differ from the pinned commit")
        verified[relative] = data

    if worktree_paths.difference(verified) or any(
        _ordinary_file(repository, path, missing_ok=True) is not None
        for path in extras.difference(verified)
    ):
        raise ValueError("Git source includes uncommitted build inputs")
    return repository, {path.as_posix(): data for path, data in verified.items()}
