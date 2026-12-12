"""Read and execute a repository's distribution plan."""

import json
import ntpath
import os
import re
import subprocess
import sys
from functools import partial
from pathlib import Path

from .adapters import make_tooling_command, python_command, tooling_command
from .artifacts import canonical_relative
from .manifest import read_section
from .workspaces import temporary_workspace

PLATFORMS = ("macos", "windows", "linux")
HOSTS = {"darwin": "macos", "win32": "windows", "linux": "linux"}
DEFAULT_NUGET_RUNTIMES = ("osx-arm64", "osx-x64", "win-x64")
NUGET_PROJECT_FILES = ("project", "nuget_config", "readme", "license")
PACKAGE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.nupkg")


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
    data = read_section(root, "distribution")
    packaging = data.pop("nuget", None)
    plan = _platform_commands(data) if data or packaging is None else {}
    if packaging is not None:
        if isinstance(packaging, dict) and packaging.keys() == {"pack"}:
            script = ordinary_file(root, packaging["pack"])
            relative = script.relative_to(root).as_posix()
            if script.suffix != ".py" or packaging["pack"] != relative:
                raise ValueError(
                    "nuget.pack must select a Python script by its checkout-relative path"
                )
        else:
            _validate_native_package(packaging)
        plan["nuget"] = packaging
    return plan


def _validate_native_package(settings):
    if not isinstance(settings, dict):
        raise ValueError("Declare the NuGet package project or a pack script")
    options = {"require_all", "notice_prefix", "verify_headers"}
    if any(
        type(settings.get(name, False)) is not bool for name in ("require_all", "verify_headers")
    ):
        raise ValueError("NuGet require_all and verify_headers must be booleans")
    prefix = settings.get("notice_prefix", "licenses")
    if settings.get("native") is True and settings.keys() <= options | {"native"}:
        # Hosted checks compare this plan with the producer's pinned CLI before execution.
        if prefix not in ("licenses", "ThirdParty"):
            raise ValueError("Invalid legacy NuGet notice prefix")
        return
    required = {"package_id", *NUGET_PROJECT_FILES}
    if not required <= settings.keys() <= required | options:
        raise ValueError(
            "Declare package_id, project, nuget_config, readme and license in distribution.nuget"
        )
    package_id = settings["package_id"]
    if not isinstance(package_id, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]*", package_id
    ):
        raise ValueError("Invalid NuGet package_id")
    for value in [prefix, *(settings[name] for name in NUGET_PROJECT_FILES)]:
        if not _argument(value) or ntpath.isreserved(value) or not canonical_relative(value):
            raise ValueError("NuGet paths must use portable checkout-relative spellings")
    if prefix.split("/")[0].casefold() in {"license", "readme.md", "lib", "runtimes"}:
        raise ValueError("Select a notice_prefix outside reserved package paths")
    if not settings["project"].lower().endswith(".csproj"):
        raise ValueError("Select the managed .csproj under distribution.nuget.project")


def expand_command(argv, *, temp, tooling):
    paths = {"temp": str(temp), "tooling": str(tooling)}
    return [
        re.sub(r"\{(temp|tooling)\}", lambda token: paths[token[1]], argument) for argument in argv
    ]


def resolve_command(argv, launchers):
    command, *arguments = argv
    launcher = launchers.get(command)
    return launcher(*arguments) if launcher is not None else [command, *arguments]


def validate_nuget_request(runtimes, result=None):
    if not runtimes or len(set(runtimes)) != len(runtimes) or not all(map(_argument, runtimes)):
        raise ValueError("Select distinct nonempty NuGet runtime identifiers")
    if result is not None and (
        result.exists() or result.is_symlink() or not result.parent.is_dir()
    ):
        raise ValueError("The NuGet result path must name a new file in an existing directory")
    return None if result is None else result.parent.resolve() / result.name


def nuget_pack_options(runtimes, result=None, *, sources=()):
    validate_nuget_request(runtimes, result)
    options = [item for runtime in runtimes for item in ("--runtime", runtime)]
    options.extend(item for source in sources for item in ("--package-source", str(source)))
    if result is not None:
        options.extend(("--result", str(result)))
    return options


def validate_package_names(names):
    if (
        not names
        or any(
            not PACKAGE_NAME.fullmatch(name) or ".." in name or ntpath.isreserved(name)
            for name in names
        )
        or len({name.casefold() for name in names}) != len(names)
    ):
        raise ValueError("Expected distinct ordinary NuGet package names")


def write_nuget_results(packages, result, canonical):
    if result is not None:
        if result.parent.resolve() / result.name != canonical:
            raise ValueError("The NuGet result directory changed during packing")
        names = [package.name for package in packages]
        validate_package_names(names)
        with result.open("x", encoding="utf-8", newline="\n") as output:
            output.write("\n".join(names) + ("\n" if len(names) > 1 else ""))


def nuget_result_names(content):
    if not content.strip():
        raise ValueError("The NuGet packer must write a nonempty package result file")
    names = content.replace("\r\n", "\n").removesuffix("\n").split("\n")
    validate_package_names(names)
    return names


def run_nuget_packer(run, runtimes, result=None, *, sources=()):
    """Invoke the selected packer and admit its ordered package names."""
    options = nuget_pack_options(runtimes, result, sources=sources)
    canonical = None if result is None else result.parent.resolve() / result.name
    run(*options)
    if result is None:
        return None
    if result.is_symlink() or result.resolve() != canonical or not result.is_file():
        raise ValueError("The NuGet packer must write a nonempty package result file")
    return nuget_result_names(result.read_bytes().decode("utf-8"))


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
    pack = operations.add_parser("pack-nuget", help="Invoke the SDK's declared NuGet packer")
    pack.add_argument("--runtime", action="append", required=True, help="NuGet runtime identifier")
    pack.add_argument("--package-source", action="append", default=[], help="Explicit restore feed")
    pack.add_argument("--result", type=Path, help="New file recording the resulting package names")
    for operation in (plan, check, pack):
        operation.add_argument("--root", type=Path, help="SDK checkout directory; defaults to cwd")
        operation.set_defaults(handler=run_operation)


def run_operation(args, *, root):
    try:
        result = args.result.absolute() if getattr(args, "result", None) else None
        root = (args.root or root).resolve(strict=True)
        plan = load_plan(root)
        if args.operation == "plan":
            print(json.dumps(plan, indent=2, sort_keys=True))
        elif args.operation == "check":
            execute(plan, root, args.platform or HOSTS.get(sys.platform))
        else:
            if (packaging := plan.get("nuget")) is None:
                raise ValueError("Declare the NuGet package project or a pack script")
            if "pack" in packaging:

                def pack(*options):
                    command = python_command(root, packaging["pack"], *options)
                    subprocess.run(command, cwd=root, check=True)

                run_nuget_packer(pack, args.runtime, result, sources=args.package_source)
            else:
                from .nuget import pack_declared

                canonical = validate_nuget_request(args.runtime, result)
                package = pack_declared(root, args.runtime, sources=args.package_source)
                write_nuget_results((package,), result, canonical)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None
