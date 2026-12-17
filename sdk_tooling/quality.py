"""Forward the quality command to Rust."""

from . import cargo_tools
from .git_context import repository_environment


def run_quality(root, arguments):
    return cargo_tools.run(root, "quality", arguments, env=repository_environment()).returncode
