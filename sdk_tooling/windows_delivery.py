"""Stage native Windows x64 artifacts and verify their acceptance source."""

import os
import re
import shutil
from pathlib import Path

from . import artifacts, vm_environment, windows
from .ffi import NOTICE_TARGETS
from .git_context import checkout_status
from .workspaces import temporary_workspace

TARGET = windows.MSVC_TARGETS["x64"]
RID = "win-x64"


def locked_fetch_args(*, notice_targets=NOTICE_TARGETS):
    """Fetch the x64 build and notice graphs before offline inspection."""
    targets = dict.fromkeys((TARGET, *notice_targets))
    flags = (argument for target in targets for argument in ("--target", target))
    return ("cargo", "fetch", "--locked", *flags)


def stage_verified_library(native, built, candidate, receipt, tooling=artifacts):
    """Copy a verified x64 DLL and its import library for an independent consumer."""
    dll = native.library + ".dll"
    expected = {name: receipt["outputs"][name] for name in (dll, dll + ".lib")}
    if any(not isinstance(digest, str) for digest in expected.values()):
        raise ValueError("Staged DLL or import library differs from its verified receipt")
    return tuple(
        tooling.stage_native(built / name, candidate / name, expected_sha256=digest)
        for name, digest in expected.items()
    )


def acceptance_source(root, *, match_actions=False, environment=None):
    """Identify the exact clean checkout or captured Windows source snapshot."""
    env = os.environ if environment is None else environment
    captured = vm_environment.source_identity(env)
    if captured is None:
        commit, dirty = checkout_status(root, env=env)
        if dirty:
            raise ValueError("Windows x64 acceptance requires a clean committed checkout")
        fingerprint = None
    else:
        commit, fingerprint = captured
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", commit or ""):
        raise ValueError("Windows x64 acceptance requires the full source commit SHA")
    if match_actions and env.get("GITHUB_SHA", commit) != commit:
        raise ValueError("Windows x64 acceptance source differs from the Actions revision")
    return commit, fingerprint


def _ordinary_path(path):
    return not (path.is_symlink() or path.is_junction())


def export_native(built, inventory, artifact_root):
    """Export an exact accepted x64 build and receipt under the caller's build lock."""
    built = Path(built).resolve(strict=True)
    root = Path(artifact_root).resolve()
    destination = root / "sdk-windows" / RID

    def require_new_output():
        parent = destination.parent.resolve()
        if (
            not _ordinary_path(destination)
            or destination.exists()
            or not parent.is_relative_to(root)
            or parent.is_relative_to(built)
        ):
            raise ValueError(
                "Windows native export requires a new directory inside the artifact root"
            )

    require_new_output()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with temporary_workspace(destination.parent, prefix="native-export-") as temporary:
        stage = temporary / RID
        shutil.copytree(built, stage, symlinks=True)
        if artifacts.hashes(artifacts.files(stage), stage) != inventory:
            raise ValueError("Exported Windows native files differ from the accepted build")
        require_new_output()
        stage.rename(destination)
