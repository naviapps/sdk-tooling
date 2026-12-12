"""Select a checkout without inheriting repository paths from Git hooks."""

import os
import re
import subprocess

INSPECTION_OPTIONS = ("-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false")

_SOURCE_URL = re.compile(r"https://([a-z0-9.-]+)(?::([1-9][0-9]{0,4}))?/([A-Za-z0-9._~/-]+)")

_REPOSITORY_VARIABLES = {
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_QUARANTINE_PATH",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
}


def source_url(url):
    """Require an exact HTTPS Git URL that can be written literally to Git configuration."""
    match = _SOURCE_URL.fullmatch(url) if isinstance(url, str) else None
    if match:
        host, port, path = match.groups()
        if (
            len(host) <= 253
            and all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in host.split(".")
            )
            and (port is None or (port != "443" and int(port) <= 65535))
            and all(part.lower() not in ("", ".", "..", ".git") for part in path.split("/"))
        ):
            return url
    raise ValueError("Select a canonical HTTPS Git URL without credentials, query or fragment")


def repository_environment(environment=None):
    """Retain Git configuration while discarding another checkout's paths."""
    inherited = os.environ if environment is None else environment
    return {
        key: value for key, value in inherited.items() if key.upper() not in _REPOSITORY_VARIABLES
    }


def inspection_environment(env=None):
    if env is None:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    return dict(env, GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")


def checkout_status(root, *pathspec, env=None, isolated=False):
    """Read checkout HEAD and path-scoped dirtiness from the same status report."""
    output = subprocess.check_output(
        [
            "git",
            *(INSPECTION_OPTIONS if isolated else ()),
            "status",
            "--porcelain=v2",
            "--branch",
            "--no-ahead-behind",
            "--untracked-files=all",
            "-z",
            "--",
            *pathspec,
        ],
        cwd=root,
        env=inspection_environment(env) if isolated else env,
    )
    revision = None
    for record in output.removesuffix(b"\0").split(b"\0"):
        if not record.startswith(b"# "):
            # The first file record already proves the checkout is dirty.
            return revision, True
        if record.startswith(b"# branch.oid "):
            oid = record.removeprefix(b"# branch.oid ")
            revision = None if oid == b"(initial)" else oid.decode("ascii")
    return revision, False
