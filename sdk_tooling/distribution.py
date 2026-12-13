"""Read and execute a repository's distribution plan."""

import json
import os
import re
import subprocess
import sys
from functools import partial
from pathlib import Path

from .adapters import make_tooling_command, python_command, tooling_command
from .manifest import read_section
from .workspaces import temporary_workspace

PLATFORMS = ("macos", "windows", "linux")
HOSTS = {"darwin": "macos", "win32": "windows", "linux": "linux"}
PREPARE_RUST_COMMAND = ("sdk-tooling", "distribution", "prepare-rust")


def rust_preparation(platform):
    if platform == "macos":
        from .ffi import DARWIN_TARGETS

        return (
            ("rustup", "target", "add", *DARWIN_TARGETS),
            ("cargo", "fetch", "--locked"),
        )
    if platform == "windows":
        return (("rustup", "install", "--no-self-update"),)
    raise ValueError("Rust distribution preparation requires macOS or Windows")


def ordinary_file(root, value):
    if not isinstance(value, (str, Path)):
        raise ValueError("Select a checkout-relative file")
    relative = Path(value)
    path = root / relative
    if (
        relative.is_absolute()
        or not relative.parts
        or ".." in relative.parts
        or path.resolve() != path
        or not path.is_file()
    ):
        raise ValueError(f"Expected an ordinary file inside the checkout: {value}")
    return path


def _argument(value):
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def _platform_commands(data):
    if not data or data.keys() - set(PLATFORMS):
        raise ValueError(f"Declare distribution commands under {' or '.join(PLATFORMS)}")

    plan = {}
    for platform, settings in data.items():
        if not isinstance(settings, dict) or settings.keys() - {"commands"}:
            raise ValueError(f"Declare commands for {platform}")
        commands = settings.get("commands")
        if (
            not isinstance(commands, list)
            or not commands
            or not all(
                isinstance(argv, list)
                and argv
                and _argument(argv[0])
                and all(
                    isinstance(value, str) and value and value.isprintable() for value in argv[1:]
                )
                for argv in commands
            )
        ):
            raise ValueError(f"Distribution commands for {platform} must be nonempty argv arrays")
        plan[platform] = commands
    return plan


def load_plan(root):
    return _platform_commands(read_section(root, "distribution"))


def expand_command(argv, *, temp, tooling):
    paths = {"temp": str(temp), "tooling": str(tooling)}
    return [
        re.sub(r"\{(temp|tooling)\}", lambda token: paths[token[1]], argument) for argument in argv
    ]


def resolve_command(argv, launchers):
    command, *arguments = argv
    launcher = launchers.get(command)
    return launcher(*arguments) if launcher is not None else [command, *arguments]


def execute(plan, root, platform):
    if platform not in plan:
        raise ValueError(f"No distribution commands declared for {platform}")
    if platform != HOSTS.get(sys.platform):
        raise ValueError(f"The {platform} plan requires a {platform} host")
    tooling = Path(__file__).resolve().parents[1]
    env = None
    if platform != "windows" and "SDK_TOOLING" not in os.environ:
        env = dict(os.environ, SDK_TOOLING=make_tooling_command(tooling_command(root=root)))
    launchers = {
        "sdk-tooling": partial(tooling_command, root=root),
        "python": partial(python_command, root),
    }
    with temporary_workspace(None, prefix="sdk-distribution-") as scratch:
        for declared in plan[platform]:
            argv = expand_command(declared, temp=scratch, tooling=tooling)
            print("[distribution]", *argv, flush=True)
            subprocess.run(resolve_command(argv, launchers), cwd=root, env=env, check=True)


def add_command(commands):
    command = commands.add_parser(
        "distribution", help="Inspect or run a repository's distribution plan"
    )
    operations = command.add_subparsers(dest="operation", required=True)
    plan = operations.add_parser("plan", help="Read and print the commands as JSON")
    check = operations.add_parser("check", help="Execute the current host's declared commands")
    check.add_argument("--platform", choices=PLATFORMS, help="Require the selected host platform")
    prepare = operations.add_parser("prepare-rust", help="Prepare the current host's Rust inputs")
    for operation in (plan, check, prepare):
        operation.add_argument("--root", type=Path, help="SDK checkout directory; defaults to cwd")
        operation.set_defaults(handler=run_operation)


def run_operation(args, *, root):
    try:
        root = (args.root or root).resolve(strict=True)
        host = HOSTS.get(sys.platform)
        if args.operation == "prepare-rust":
            for command in rust_preparation(host):
                subprocess.run(command, cwd=root, check=True)
            return
        plan = load_plan(root)
        if args.operation == "plan":
            print(json.dumps(plan, indent=2, sort_keys=True))
        else:
            execute(plan, root, args.platform or host)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None
