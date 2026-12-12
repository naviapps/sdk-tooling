"""Source fingerprints and transactional publication of generated SDK artifacts."""

import errno
import hashlib
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath


def canonical_relative(value):
    """Parse a portable relative spelling before applying a caller's path policy."""
    path = PurePosixPath(value)
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != value
        or ".." in path.parts
        or "\\" in value
        or PureWindowsPath(value).drive
    ):
        return None
    return path


@contextmanager
def build_lock(directory):
    """One publisher per SDK checkout; unrelated checkouts remain independent."""
    directory = Path(directory)
    if directory.is_symlink():
        raise ValueError("Native build directory must not be a symlink")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "native.lock"
    if path.is_symlink():
        raise ValueError("Native build lock must be an ordinary file")
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            if path.stat().st_size == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            contention = (errno.EACCES,)
            acquire = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            release = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            contention = (errno.EAGAIN, errno.EWOULDBLOCK)
            acquire = lambda: fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = lambda: fcntl.flock(stream, fcntl.LOCK_UN)
        try:
            acquire()
        except OSError as error:
            if error.errno in contention:
                raise RuntimeError(f"Another native build owns this SDK checkout: {path}") from None
            error.add_note(f"Could not acquire native build lock: {path}")
            raise
        try:
            yield
        finally:
            stream.seek(0)
            release()


def hashes(paths, root):
    root = Path(root).resolve()
    result = {}
    for path in sorted(set(map(Path, paths))):
        # Normalize parent aliases such as /var -> /private/var while hashing a
        # file symlink itself rather than the file it names.
        path = path.parent.resolve() / path.name
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            result[relative] = hashlib.sha256(("symlink:" + os.readlink(path)).encode()).hexdigest()
        else:
            result[relative] = file_sha256(path)
    return result


def file_sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def copy_sha256(source, destination):
    """Copy binary streams and return the SHA-256 of the transferred bytes."""
    digest = hashlib.sha256()
    while block := source.read(1024 * 1024):
        if destination.write(block) != len(block):
            raise OSError("Incomplete artifact copy")
        digest.update(block)
    return digest.hexdigest()


def stage_file(source, destination, *, expected_sha256=None):
    """Atomically stage verified bytes, using the current source if no digest is supplied."""
    source = Path(source).resolve(strict=True)
    if destination.is_symlink() or source == destination.resolve():
        raise ValueError("Native staging requires a separate regular-file destination")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix="native-stage-") as directory:
        staged = Path(directory) / destination.name
        if expected_sha256 is None:
            with source.open("rb") as stream, staged.open("xb") as output:
                expected = copy_sha256(stream, output)
        else:
            expected = expected_sha256
            shutil.copyfile(source, staged)
        if file_sha256(staged) != expected or file_sha256(source) != expected:
            raise ValueError("Native staging changed the accepted artifact bytes")
        os.replace(staged, destination)
    return expected


def stage_native(source, destination, *, expected_sha256=None):
    """Stage an accepted native library and return the path for its consumer."""
    destination = Path(destination)
    stage_file(source, destination, expected_sha256=expected_sha256)
    return destination


def files(root):
    return sorted(path for path in Path(root).rglob("*") if path.is_file() or path.is_symlink())


def write_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + ".pending")
    owned = False
    try:
        with temporary.open("x", encoding="utf-8") as output:
            owned = True
            json.dump(value, output, indent=2, sort_keys=True)
            output.write("\n")
        os.replace(temporary, path)
    finally:
        if owned:
            temporary.unlink(missing_ok=True)


def publish(stage, destination, verify):
    """Swap a complete staged directory, retaining the old tree if rollback fails."""
    stage, destination = Path(stage), Path(destination)
    if (
        stage.is_symlink()
        or not stage.is_dir()
        or destination.is_symlink()
        or (destination.exists() and not destination.is_dir())
    ):
        raise ValueError("Artifact publication requires ordinary staged/destination directories")
    source_path, target_path = stage.resolve(), destination.resolve()
    if source_path.is_relative_to(target_path) or target_path.is_relative_to(source_path):
        raise ValueError("Artifact staging and destination must be disjoint")

    rejected = stage.parent / "rejected-artifacts"
    if rejected.exists() or rejected.is_symlink():
        raise FileExistsError("Artifact publication staging is already occupied")
    _publish(((stage, destination),), verify, rejected={destination: rejected})


def publish_framework(framework, receipt, destination, verify):
    """Replace one staged framework bundle and its receipt under the publisher lock."""
    bundle_target, receipt_target = destination / framework.name, destination / receipt.name
    staged_parent, target_parent = framework.parent.resolve(), destination.resolve()
    if (
        not destination.is_dir()
        or destination.is_symlink()
        or not framework.is_dir()
        or framework.is_symlink()
        or not receipt.is_file()
        or receipt.is_symlink()
        or bundle_target.is_symlink()
        or (bundle_target.exists() and not bundle_target.is_dir())
        or receipt_target.is_symlink()
        or (receipt_target.exists() and not receipt_target.is_file())
        or receipt.parent.resolve() != staged_parent
        or staged_parent.is_relative_to(target_parent)
        or target_parent.is_relative_to(staged_parent)
    ):
        raise ValueError(
            "Framework publication requires separate ordinary bundle and receipt paths"
        )
    _publish(
        ((framework, bundle_target), (receipt, receipt_target)),
        verify,
        rejected={bundle_target: framework},
    )


def publish_files(staged, verify):
    """Replace owned artifact files under the caller's publisher lock."""
    for source, target in staged:
        if (
            source.is_symlink()
            or not source.is_file()
            or target.is_symlink()
            or (target.exists() and not target.is_file())
        ):
            raise ValueError("Package publication requires ordinary package/receipt files")
    _publish(staged, verify)


def _publish(staged, verify, *, rejected=None):
    rejected = rejected or {}
    replacing_tree = bool(rejected) and len(staged) == 1
    destination = staged[0][1]
    previous = [target for _, target in staged if target.exists()]
    # The caller disposes of its staging directory even when rollback raises.
    recovery = (
        Path(tempfile.mkdtemp(prefix=f".{destination.name}.rollback-", dir=destination.parent))
        if previous
        else None
    )
    backups = {
        target: recovery / ("previous-artifacts" if replacing_tree else target.name)
        for target in previous
    }
    try:
        for target, backup in backups.items():
            os.replace(target, backup)
        for source, target in staged:
            os.replace(source, target)
        verify()
    except BaseException:
        try:
            for source, target in staged:
                # A directory rename cannot overwrite a populated candidate.
                if target in rejected and not source.exists() and target.exists():
                    os.replace(target, rejected[target])
                if (backup := backups.get(target)) is not None:
                    if backup.exists():
                        os.replace(backup, target)
                elif target not in rejected and not source.exists():
                    target.unlink(missing_ok=True)
        except BaseException as rollback_error:
            retained = next((backup for backup in backups.values() if backup.exists()), None)
            if retained is not None:
                kind = "artifacts" if rejected else "package files"
                location = retained if replacing_tree else recovery
                rollback_error.add_note(f"Previous {kind} retained at {location}")
            raise
        if recovery is not None:
            recovery.rmdir()
        raise
    if recovery is not None:
        shutil.rmtree(recovery)
