"""Select a checkout without inheriting repository paths from Git hooks."""

import os
import re
import subprocess
from pathlib import Path

from .cargo_tools import source_root

INSPECTION_OPTIONS = ("-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false")
REPOSITORY_VARIABLES_SOURCE = "crates/git-repository-variables.txt"

_SOURCE_URL = re.compile(r"https://([a-z0-9.-]+)(?::([1-9][0-9]{0,4}))?/([A-Za-z0-9._~/-]+)")

_REPOSITORY_VARIABLES = frozenset(
    (source_root() / REPOSITORY_VARIABLES_SOURCE).read_text(encoding="ascii").splitlines()
)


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
        env = {
            key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")
        }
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


def verify_checkout_revision(root, revision):
    """Require the exact clean checkout, independent of the caller's Git settings."""
    location = subprocess.check_output(
        ["git", *INSPECTION_OPTIONS, "rev-parse", "--show-toplevel"],
        cwd=root,
        env=inspection_environment(),
        text=True,
    ).rstrip("\r\n")
    if Path(location).resolve(strict=True) != root or checkout_status(root, isolated=True) != (
        revision,
        False,
    ):
        raise ValueError("The SDK checkout differs from its accepted revision")


def detached_checkout(source, revision, destination):
    """Materialize only the selected commit from a clean local SDK checkout."""
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", revision):
        raise ValueError("The SDK source requires a full commit SHA")
    verify_checkout_revision(source, revision)
    destination.mkdir()
    environment = dict(inspection_environment(), GIT_ALLOW_PROTOCOL="file")

    def git(*arguments):
        subprocess.run(
            ["git", *INSPECTION_OPTIONS, *arguments],
            cwd=destination,
            env=environment,
            stdout=subprocess.DEVNULL,
            check=True,
        )

    object_format = "sha1" if len(revision) == 40 else "sha256"
    git("init", "--quiet", "--template=", "--object-format=" + object_format)
    git("config", "core.autocrlf", "false")
    git("config", "core.longpaths", "true")
    git(
        "fetch",
        "--quiet",
        "--depth=1",
        "--no-tags",
        "--no-recurse-submodules",
        "--",
        source,
        revision,
    )
    git("checkout", "--quiet", "--detach", revision)
    verify_checkout_revision(destination, revision)
