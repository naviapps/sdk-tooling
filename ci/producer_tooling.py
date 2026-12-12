"""Select the SDK producer's immutable tools from the workflow's repository."""

import re
import subprocess
import sys
import tomllib
from importlib import import_module
from pathlib import Path

TOOLING_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLING_ROOT))
manifest = import_module("sdk_tooling.manifest")
ordinary_file = import_module("sdk_tooling.distribution").ordinary_file


def mise_configuration(source):
    path = source / "mise.toml"
    if not path.exists() and not path.is_symlink():
        return {}
    with ordinary_file(source.resolve(), path.name).open("rb") as stream:
        return tomllib.load(stream)


def tooling_revision(source, repository):
    if revision := manifest.tooling_revision(source):
        return revision
    # SDKs pinned before [tooling] recorded their immutable revision in this exact task.
    tasks = mise_configuration(source).get("tasks")
    task = tasks.get("sdk-tooling") if isinstance(tasks, dict) else None
    command = task.get("run") if isinstance(task, dict) else None
    pattern = rf"uvx --from git\+https://github\.com/{re.escape(repository)}\.git@([a-f0-9]{{40}}) sdk-tooling"
    match = re.fullmatch(pattern, command) if isinstance(command, str) else None
    if match is None:
        raise ValueError(
            "Declare [tooling].revision or an exact legacy SDK Tooling pin in mise.toml"
        )
    return match[1]


def select_workflow_ancestor(source, checkout, repository):
    """Select the producer CLI after proving the commit belongs to the fixed workflow history."""
    revision = tooling_revision(source, repository)
    git = ("git", "--no-replace-objects")
    subprocess.run(
        [*git, "merge-base", "--is-ancestor", revision, "HEAD"], cwd=checkout, check=True
    )
    subprocess.run([*git, "checkout", "--quiet", "--detach", revision], cwd=checkout, check=True)


if __name__ == "__main__":
    select_workflow_ancestor(Path.cwd(), TOOLING_ROOT, sys.argv[1])
