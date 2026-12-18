"""Select the host tools and source identity shared by Windows x64 checks."""

import os
import re
import shutil
from pathlib import Path

from . import artifacts, cargo_tools, vm_environment, windows
from .distribution import ordinary_file
from .git_context import checkout_status

TARGET = windows.MSVC_TARGETS["x64"]
RID = "win-x64"
TOOLING_ROOT = Path(__file__).resolve().parents[1]


def stage_registry(root, environment, workspace):
    """Build the locked registry helper and stage bytes to verify before execution."""
    rust_root = cargo_tools.source_root()
    binary = cargo_tools.build_executable(
        rust_root,
        "cargo-registry",
        "sdk-cargo-registry",
        env=environment,
        target_dir=root / "target" / "sdk-tooling",
    )
    executable = workspace / binary.name
    digest = artifacts.stage_file(binary, executable)
    shutil.copymode(binary, executable)

    def checked_executable():
        if artifacts.file_sha256(ordinary_file(workspace, executable.name)) != digest:
            raise ValueError("The Windows acceptance helper changed during inspection")
        return executable

    return rust_root, checked_executable


def x64_environment(environment, *, configure=None):
    host = windows.host_architecture()
    env, tools = windows.native_msvc_environment(host, environment, target_architecture="x64")
    # Native Windows and its x64 emulation run the accepted target directly.
    env.pop("CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUNNER", None)
    if configure is not None:
        env = configure(env)
    env["RUSTUP_AUTO_INSTALL"] = "0"
    return host, env, tools


def acceptance_source(
    root,
    *,
    match_actions=False,
    environment=None,
    require_fingerprint=True,
    isolated_checkout=False,
):
    """Identify the exact clean checkout or captured Windows source snapshot."""
    env = os.environ if environment is None else environment
    captured = vm_environment.source_identity(env, require_fingerprint=require_fingerprint)
    if captured is None:
        commit, dirty = checkout_status(
            root, env=None if isolated_checkout else env, isolated=isolated_checkout
        )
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
