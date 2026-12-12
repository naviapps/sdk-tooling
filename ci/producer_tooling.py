"""Select the SDK producer's immutable tools from the workflow's repository."""

import subprocess
import sys
from importlib import import_module
from pathlib import Path

TOOLING_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLING_ROOT))
adapters = import_module("sdk_tooling.adapters")


def tooling_revision(source, repository):
    return adapters.producer_tooling_revision(source, f"https://github.com/{repository}.git")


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
