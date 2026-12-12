"""Own and remove disposable workspaces used to execute SDK fixtures."""

import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


def _extended_windows_path(path):
    if path.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def _cleanup_workspace(directory):
    # Bound the wait for Windows executable or DLL removal after process exit to 25.5 seconds.
    for delay in (0.1, 0.2, 0.4, 0.8, 1.6, 3.2, 6.4, 12.8):
        try:
            directory.cleanup()
        except OSError as error:
            if getattr(error, "winerror", None) not in {5, 32, 33, 145}:
                raise
            time.sleep(delay)
        else:
            return
    directory.cleanup()


@contextmanager
def temporary_workspace(parent, *, prefix):
    """Own and remove one fresh workspace, allowing Windows file locks to clear."""
    cleanup_parent = parent
    if os.name == "nt":
        parent = str(Path(tempfile.gettempdir() if parent is None else parent).resolve(strict=True))
        cleanup_parent = _extended_windows_path(parent)
    directory = tempfile.TemporaryDirectory(dir=cleanup_parent, prefix=prefix)
    work = Path(directory.name)
    try:
        if cleanup_parent != parent:
            # Keep the extended path inside TemporaryDirectory and pass the ordinary path to tools.
            work = Path(parent) / work.relative_to(cleanup_parent)
        yield work
    except BaseException as error:
        try:
            _cleanup_workspace(directory)
        except OSError as cleanup_error:
            error.add_note(f"Could not remove temporary workspace {work}: {cleanup_error}")
        raise
    else:
        _cleanup_workspace(directory)
