"""Stage a pinned Swift consumer's fresh Git repositories from available local objects."""

import json
import re
import subprocess
from pathlib import Path

from ..git_context import INSPECTION_OPTIONS, inspection_environment

_HTTPS_SOURCE = re.compile(r"https://[A-Za-z0-9.-]+(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)+")
_SEMVER_TAG = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?")
_SHA1 = re.compile(r"[a-f0-9]{40}")


def _version_pins(lockfile):
    try:
        document = json.loads(lockfile.read_bytes())
        if document["version"] not in (2, 3):
            return {}
        pins = document["pins"]
        if not isinstance(pins, list):
            return {}
    except (OSError, ValueError, TypeError, KeyError):
        return {}

    versions = {}
    for pin in pins:
        if not isinstance(pin, dict) or pin.get("kind") != "remoteSourceControl":
            continue
        location, state = pin.get("location"), pin.get("state")
        if not isinstance(location, str) or not _HTTPS_SOURCE.fullmatch(location):
            continue
        if location in versions:
            return {}
        if not isinstance(state, dict) or state.get("branch") is not None:
            continue
        version, revision = state.get("version"), state.get("revision")
        if (
            isinstance(version, str)
            and _SEMVER_TAG.fullmatch(version)
            and isinstance(revision, str)
            and _SHA1.fullmatch(revision)
        ):
            versions[location] = version, revision
    return versions


def stage_local_mirrors(root: Path, lockfile: Path, work: Path, configuration: Path):
    """Use exact tags from the SDK's own SwiftPM cache when it has them."""
    repositories = root / ".build/repositories"
    try:
        if repositories.resolve(strict=True) != repositories:
            return
        candidates = tuple(repositories.iterdir())
    except (OSError, RuntimeError):
        return
    pins = _version_pins(lockfile)
    if not pins:
        return
    env = dict(
        inspection_environment(),
        GIT_ALLOW_PROTOCOL="file",
    )

    def git(path, *args):
        return subprocess.check_output(
            ["git", *INSPECTION_OPTIONS, "-C", str(path), *args],
            env=env,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            text=True,
        ).strip()

    mirrors = []
    for index, source in enumerate(candidates):
        if not source.is_dir() or source.is_symlink():
            continue
        try:
            location = git(
                source, "config", "--local", "--no-includes", "--get", "remote.origin.url"
            )
            if location not in pins or git(source, "rev-parse", "--is-bare-repository") != "true":
                continue
            version, revision = pins[location]
            tags = git(source, "tag", "--points-at", revision, "--list", version, "v" + version)
            if not tags:
                continue
            ref = "refs/tags/" + tags.splitlines()[0]
            basename = location.rsplit("/", 1)[1].removesuffix(".git")
            mirror = work / f"swift-pin-{index}" / (basename + ".git")
            mirror.mkdir(parents=True)
            git(mirror, "init", "--bare", "--quiet", "--template=", "--object-format=sha1")
            git(
                mirror,
                "-c",
                "fetch.fsckObjects=true",
                "fetch",
                "--quiet",
                "--depth=1",
                "--no-tags",
                "--",
                source.as_uri(),
                f"{ref}:{ref}",
            )
            if git(mirror, "rev-parse", "--verify", ref + "^{commit}") == revision:
                mirrors.append({"original": location, "mirror": mirror.as_uri()})
                del pins[location]
        except (OSError, ValueError, subprocess.SubprocessError):
            # An unavailable cache never changes the SwiftPM lock or its ordinary fetch path.
            continue
    if mirrors:
        configuration.parent.mkdir(parents=True, exist_ok=True)
        configuration.write_text(json.dumps({"version": 1, "object": mirrors}), encoding="utf-8")
