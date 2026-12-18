"""Verify selected Cargo Git source files against one pinned checkout."""

import hashlib
import os
import re
import stat
import tomllib
from collections.abc import Iterable
from functools import cache, partial
from pathlib import Path, PurePosixPath

_CARGO_MARKER = PurePosixPath(".cargo-ok")
_NOTICE_PREFIXES = ("license", "copying", "notice", "copyright")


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
    repository, files, _ = _verify_checkout(
        crate, revision, git, extra_paths=extra_paths, omit=omit
    )
    return repository, files


def verify_checkouts(
    requests: Iterable[tuple[Path, str, Iterable[str]]], git
) -> list[tuple[Path, dict[str, bytes]]]:
    """Verify crate paths and explicit extras, returning results in request order.

    Each request specifies a crate directory, a pinned revision and optional
    repository-relative file names. The caller supplies an isolated
    ``git(directory, operation, *args)``. Each result contains the verified
    checkout root and only the verified files selected by that request.
    """
    verified = {}
    for repository, revision, run, group in _checkout_groups(requests, git):
        scopes = [(crate, extras) for _, crate, extras in group]
        files, _ = _verify_scopes(repository, revision, run, scopes)
        for (index, _, _), selection in zip(group, files, strict=True):
            verified[index] = (repository, selection)
    return [verified[index] for index in range(len(verified))]


def _checkout_groups(requests, git):
    groups = {}
    for index, (crate, revision, selection) in enumerate(requests):
        repository = _checkout_root(crate, revision, partial(git, crate))
        groups.setdefault((repository, revision), []).append((index, crate, selection))
    for (repository, revision), group in groups.items():
        run = partial(git, repository)
        _require_clean_checkout(run)
        yield repository, revision, run, group


def _checkout_root(crate, revision, git):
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
    return repository


def _require_clean_checkout(git):
    status = git("Git worktree status", "status", "--porcelain=v1", "--untracked-files=all", "-z")
    # Only Cargo's untracked root completion marker is outside the source inventory.
    if any(entry and entry != b"?? .cargo-ok" for entry in status.split(b"\0")):
        raise ValueError("Git dependency must be clean, including untracked files")


def _verify_checkout(crate, revision, git, *, extra_paths, omit=(), include_trees=False):
    repository = _checkout_root(crate, revision, git)
    _require_clean_checkout(git)
    (files,), tree = _verify_scopes(
        repository,
        revision,
        git,
        [(crate, extra_paths(repository))],
        omit=omit,
        include_trees=include_trees,
    )
    return repository, files, tree


def _verify_scopes(repository, revision, git, scopes, *, omit=(), include_trees=False):
    omit = {".git", *omit}
    selections = [
        (
            PurePosixPath(crate.relative_to(repository).as_posix()),
            {_relative(name) for name in extras},
        )
        for crate, extras in scopes
    ]
    worktree_paths = {
        path for crate, _ in scopes for path in _worktree_paths(crate, repository, omit)
    }
    prefixes = {prefix.as_posix() for prefix, _ in selections}
    extras = {path for _, names in selections for path in names}
    scope = () if "." in prefixes else ("--", *sorted(prefixes | {p.as_posix() for p in extras}))
    tree = git(
        "Git source tree",
        "--literal-pathspecs",
        "ls-tree",
        "-rtz" if include_trees else "-rz",
        "--full-tree",
        revision,
        *scope,
    )
    outputs = [{} for _ in selections]
    verified = set()
    for entry in filter(None, tree.split(b"\0")):
        header, name = entry.split(b"\t", 1)
        mode, kind, digest = header.split()
        relative = _relative(name.decode())
        if include_trees and kind == b"tree":
            continue
        selected = [
            output
            for (prefix, paths), output in zip(selections, outputs, strict=True)
            if relative in paths
            or (
                relative.is_relative_to(prefix)
                and not omit.intersection(relative.relative_to(prefix).parts)
            )
        ]
        if not selected:
            continue
        if kind != b"blob" or mode not in {b"100644", b"100755"}:
            raise ValueError("Selected Git source contains unsupported links or submodules")
        data = _ordinary_file(repository, relative).read_bytes()
        blob = hashlib.sha1(f"blob {len(data)}\0".encode("ascii"))
        blob.update(data)
        if blob.hexdigest().encode("ascii") != digest:
            raise ValueError("Git source bytes differ from the pinned commit")
        verified.add(relative)
        for output in selected:
            output[relative.as_posix()] = data

    if worktree_paths.difference(verified) or any(
        _ordinary_file(repository, path, missing_ok=True) is not None
        for path in extras.difference(verified)
    ):
        raise ValueError("Git source includes uncommitted build inputs")
    return outputs, tree


def _notice_entries(tree, directory):
    prefix = directory + b"/"
    entries = []
    for entry in tree.split(b"\0"):
        metadata, _, name = entry.partition(b"\t")
        if name == directory or name.startswith(prefix):
            entries.append((name, metadata))
    return entries


def _match_notice_batch(output, blobs):
    output = memoryview(output)
    for oid, data in blobs:
        header = b"%s blob %d\n" % (oid, len(data))
        end = len(header) + len(data)
        if (
            output[: len(header)] != header
            or output[len(header) : end] != data
            or (output[end : end + 1] != b"\n")
        ):
            return False
        output = output[end + 1 :]
    return not output


def verify_inherited_notice_tree(root, revision, upstream, upstream_revision, directory, *, git):
    """Verify a retained notice tree against an independently delivered Git dependency."""
    relative = _relative(directory)
    notice = root / relative
    if not notice.is_dir():
        raise ValueError("The inherited Git notice directory is missing")
    repository, files, tree = _verify_checkout(
        notice, revision, partial(git, notice), extra_paths=lambda _: (), include_trees=True
    )
    if repository != root.resolve(strict=True):
        raise ValueError("The inherited Git notice directory must belong to the producer checkout")
    if not files.get((relative / "LICENSE").as_posix()):
        raise ValueError("The inherited Git notice directory requires a nonempty LICENSE")

    upstream_tree = git(
        upstream,
        "Git inherited notice tree",
        "--literal-pathspecs",
        "ls-tree",
        "-rtz",
        "--full-tree",
        upstream_revision,
        "--",
        directory,
    )
    directory_bytes = directory.encode()
    # Recursive ls-tree also reports ancestors. Their unrelated files are outside the notice.
    entries = _notice_entries(tree, directory_bytes)
    mismatch = "The inherited Git notice tree differs from the pinned dependency"
    if entries != _notice_entries(upstream_tree, directory_bytes):
        raise ValueError(mismatch)
    metadata = dict(entries)
    blobs = []
    for name, data in files.items():
        oid = metadata[name.encode()].split()[2]
        if not re.fullmatch(rb"[a-f0-9]{40}", oid):
            raise ValueError(mismatch)
        blobs.append((oid, data))
    # Send object IDs so filenames never need to be escaped in the batch protocol.
    output = git(
        upstream,
        "Git inherited notice bytes",
        "cat-file",
        "--batch",
        input_bytes=b"".join(oid + b"\n" for oid, _ in blobs),
    )
    if not _match_notice_batch(output, blobs):
        raise ValueError(mismatch)


def git_notice_files(
    crate: Path, revision: str, license_file: str | None, *, git
) -> dict[str, bytes]:
    """Select original crate and workspace notices from a pinned Git checkout.

    Paths in the result are relative to the containing workspace. The caller
    supplies Cargo's license-file field and decides whether a notice is required.
    """
    (notices,) = git_notice_files_batch(
        [(crate, revision, license_file)], git=lambda _, operation, *args: git(operation, *args)
    )
    return notices


def git_notice_files_batch(
    requests: Iterable[tuple[Path, str, str | None]], *, git
) -> list[dict[str, bytes]]:
    """Select Git notices in request order using one verification per checkout.

    Requests contain a crate directory, its locked revision and Cargo's optional
    license-file field. The caller supplies an isolated ``git(directory,
    operation, *args)``. Each result uses the same workspace-relative paths as
    ``git_notice_files``.
    """
    notices = {}
    for repository, revision, run, group in _checkout_groups(requests, git):
        files = _verify_notice_group(repository, revision, run, group)
        for (index, _, _), selection in zip(group, files, strict=True):
            notices[index] = selection
    return [notices[index] for index in range(len(notices))]


def _verify_notice_group(repository, revision, git, group):
    @cache
    def manifest(relative):
        path = _ordinary_file(repository, relative, missing_ok=True)
        if path is None:
            return None, False
        data = path.read_bytes()
        return data, "workspace" in tomllib.loads(data.decode("utf-8"))

    @cache
    def workspace_notices(workspace):
        tree = revision if workspace == PurePosixPath(".") else f"{revision}:{workspace.as_posix()}"
        entries = git("Git workspace notices", "ls-tree", "-z", "--full-tree", tree)
        notices = set()
        for entry in filter(None, entries.split(b"\0")):
            fields, raw_name = entry.split(b"\t", 1)
            name = raw_name.decode("utf-8")
            if fields.split()[1] == b"blob" and name.lower().startswith(_NOTICE_PREFIXES):
                notices.add((workspace / name).as_posix())
        return notices

    scopes = []
    project_notices = []
    for _, crate, license_file in group:
        extras, project = _notice_scope(
            repository, crate, license_file, manifest, workspace_notices
        )
        scopes.append((crate, extras))
        project_notices.append(project)
    files, _ = _verify_scopes(repository, revision, git, scopes)
    return [project(selection) for project, selection in zip(project_notices, files, strict=True)]


def _notice_scope(repository, crate, license_file, manifest, workspace_notices):
    crate_prefix = PurePosixPath(crate.relative_to(repository).as_posix())
    workspace = crate_prefix
    manifests = [parent / "Cargo.toml" for parent in crate_prefix.parents]
    observed = {}
    for relative in manifests:
        data, is_workspace = manifest(relative)
        observed[relative.as_posix()] = data
        if is_workspace:
            workspace = relative.parent
            break

    notices = workspace_notices(workspace)
    explicit = None
    if license_file:
        path = crate / license_file
        normalized = Path(os.path.abspath(path))
        if not normalized.is_relative_to(repository / workspace) or path.resolve() != normalized:
            raise ValueError("Unsafe upstream notice")
        explicit = normalized.relative_to(repository).as_posix()

    def project(verified):
        if any(verified.get(name) != data for name, data in observed.items()):
            raise ValueError("Git source bytes differ from the manifest used to select notices")
        if explicit is not None and explicit not in verified:
            raise ValueError("Upstream license-file is missing from its verified Git source")
        files = {}
        for name, data in sorted(verified.items()):
            path = PurePosixPath(name)
            if (
                name == explicit
                or name in notices
                or (
                    path.is_relative_to(crate_prefix)
                    and path.name.lower().startswith(_NOTICE_PREFIXES)
                )
            ):
                files[path.relative_to(workspace).as_posix()] = data
        return files

    extras = notices | {name.as_posix() for name in manifests}
    if explicit is not None:
        extras.add(explicit)
    return extras, project
