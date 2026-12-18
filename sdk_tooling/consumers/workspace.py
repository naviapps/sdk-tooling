"""Isolate independently delivered SDK fixture workspaces."""

import os
import re
import subprocess
import sys

from ..git_context import INSPECTION_OPTIONS, checkout_status, inspection_environment


def _run(command, *, cwd, env):
    try:
        return subprocess.run(command, cwd=cwd, env=env, check=True, text=True, capture_output=True)
    except subprocess.CalledProcessError as error:
        print(error.stdout or "", end="", file=sys.stderr)
        print(error.stderr or "", end="", file=sys.stderr)
        raise


def _git(root, *arguments, env=None):
    return _run(
        ["git", *INSPECTION_OPTIONS, *arguments],
        cwd=root,
        env=inspection_environment(env),
    ).stdout.strip()


def _clean_revision(root, requested):
    revision, dirty = checkout_status(root, isolated=True)
    if revision is None:
        raise ValueError("The producer source must be a clean committed SDK tree")
    if not re.fullmatch(r"[a-f0-9]{40}", requested if requested is not None else revision):
        raise ValueError("Provide a full 40-character SDK commit ID")
    if requested is not None and requested != revision:
        raise ValueError("The producer source HEAD must equal the requested SDK revision")
    if dirty:
        raise ValueError("The producer source must be a clean committed SDK tree")
    return revision


def _source_revision(root, requested):
    revision = _clean_revision(root, requested)
    return revision, _git(root, "rev-parse", "--verify", revision + "^{tree}")


def _environment(work, *, windows_architecture=None, _msvc_environment=None):
    allowed = {
        "CFFIXED_USER_HOME",
        "COMSPEC",
        "DEVELOPER_DIR",
        "HOME",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "NO_PROXY",
        "PATH",
        "PATHEXT",
        "RUSTUP_HOME",
        "SYSTEMROOT",
        "TZ",
        "WINDIR",
    }
    if windows_architecture:
        allowed.update(
            {
                "ALLUSERSPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
                "PROCESSOR_ARCHITECTURE",
                "PROCESSOR_ARCHITEW6432",
                "PROGRAMDATA",
                "PROGRAMFILES",
                "PROGRAMFILES(X86)",
                "PROGRAMW6432",
                "SYSTEMDRIVE",
                "USERPROFILE",
            }
        )
        source = os.environ
        if _msvc_environment is not None:
            # Retain the selected compiler's headers, libraries and SDK discovery settings.
            allowed.update(
                {
                    "EXTERNAL_INCLUDE",
                    "INCLUDE",
                    "LIB",
                    "LIBPATH",
                    "UCRTVERSION",
                    "UNIVERSALCRTSDKDIR",
                    "VCINSTALLDIR",
                    "VCTOOLSINSTALLDIR",
                    "VCTOOLSVERSION",
                    "VSCMD_ARG_HOST_ARCH",
                    "VSCMD_ARG_TGT_ARCH",
                    "VSCMD_VER",
                    "VSLANG",
                    "VSINSTALLDIR",
                    "WINDOWSSDKDIR",
                    "WINDOWSSDKLIBVERSION",
                    "WINDOWSSDKVERSION",
                }
            )
            source = _msvc_environment
        env = {key.upper(): value for key, value in source.items() if key.upper() in allowed}
    else:
        env = {key: value for key, value in os.environ.items() if key in allowed}
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    for key, name in {
        "TMPDIR": "tmp",
        "XDG_CONFIG_HOME": "config",
        "XDG_CACHE_HOME": "cache",
    }.items():
        path = work / name
        path.mkdir()
        env[key] = str(path)
    if os.name == "nt" or windows_architecture:
        env.update(TEMP=env["TMPDIR"], TMP=env["TMPDIR"])
    config = work / "gitconfig"
    config.write_text("", encoding="utf-8")
    env.update(
        GIT_CONFIG_GLOBAL=str(config),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="file",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
    )
    return env
