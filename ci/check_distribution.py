#!/usr/bin/env python3
"""Run distribution commands from a verified SDK checkout."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from functools import partial
from importlib import import_module
from pathlib import Path
from platform import machine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
adapters = import_module("sdk_tooling.adapters")
check_options = import_module("sdk_tooling.check_options")
dotnet_tools = import_module("sdk_tooling.dotnet")
manifest = import_module("sdk_tooling.manifest")
nuget = import_module("sdk_tooling.nuget")
distribution = import_module("sdk_tooling.distribution")
exact_cbindgen_pin = import_module("sdk_tooling.hosted_windows").exact_cbindgen_pin
git_context = import_module("sdk_tooling.git_context")
temporary_workspace = import_module("sdk_tooling.workspaces").temporary_workspace

REVISION = re.compile(r"[a-f0-9]{40}")
SHA256 = re.compile(r"[a-f0-9]{64}")
PLATFORMS = ("macos", "windows")
EXCLUDED_CHILD_VARIABLES = {
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
    "ACTIONS_RUNTIME_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GH_TOKEN",
    "GIT_ASKPASS",
    "GITHUB_ENTERPRISE_TOKEN",
    "GITHUB_TOKEN",
    "MISE_GITHUB_TOKEN",
    "SDK_TOOLING",
    "SSH_ASKPASS",
    "SSH_AUTH_SOCK",
}


def builds_xcframeworks(source, platform):
    return (
        platform == "macos" and manifest.read_section(source, "native", required=False) is not None
    )


def run(root, env, *command, stdout=None):
    print("[distribution]", *command, flush=True)
    return subprocess.run(command, cwd=root, env=env, stdout=stdout, text=True, check=True).stdout


def child_environment(revision):
    env = {
        key: value
        for key, value in git_context.repository_environment().items()
        if key.upper() not in EXCLUDED_CHILD_VARIABLES
        and not key.upper().startswith(("GIT_CONFIG_", "VM_RUNNER_", "NAVI_CI_"))
    }
    env.update(
        GITHUB_SHA=revision,
        GIT_CONFIG_COUNT="1",
        GIT_CONFIG_KEY_0="credential.helper",
        GIT_CONFIG_VALUE_0="",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
    )
    return env


def verify_checkout(root, revision, repository, env, *, require_main=False):
    if not REVISION.fullmatch(revision):
        raise ValueError("Specify the full lowercase Git commit SHA")
    top = run(root, env, "git", "rev-parse", "--show-toplevel", stdout=subprocess.PIPE)
    remote = run(root, env, "git", "remote", "get-url", "origin", stdout=subprocess.PIPE).strip()
    head, dirty = git_context.checkout_status(root, env=env, isolated=True)
    canonical = "https://github.com/" + repository
    if (
        Path(top.strip()).resolve() != root
        or head != revision
        or remote not in (canonical, canonical + ".git")
    ):
        raise ValueError(f"Checkout does not match {repository}@{revision}")
    if dirty:
        raise ValueError(f"Distribution requires a clean checkout of {repository}")
    if require_main:
        # Run SDK code only after its commit is known to belong to the default release branch.
        run(root, env, "git", "merge-base", "--is-ancestor", revision, "refs/remotes/origin/main")


def read_regular(source, relative):
    return distribution.ordinary_file(source.resolve(), relative).read_bytes()


def pinned_cli(tooling):
    launcher = "ci/run_sdk_tooling.py"
    distribution.ordinary_file(tooling.resolve(), launcher)
    return (sys.executable, "-I", "-B", str(tooling / launcher))


def mise_configuration(source):
    if (source / "mise.toml").exists():
        return tomllib.loads(read_regular(source, "mise.toml").decode("utf-8"))
    return {}


def tooling_revision(source, repository):
    return adapters.tooling_task_revision(
        mise_configuration(source), f"https://github.com/{repository}.git"
    )


def has_dotnet_pin(source):
    path = source / "global.json"
    if not (path.exists() or path.is_symlink()):
        return False
    read_regular(source, "global.json")
    return True


def windows_rust_pin(source):
    if not (source / "rust-toolchain.toml").exists():
        return ""
    manifest = tomllib.loads(read_regular(source, "rust-toolchain.toml").decode("utf-8"))
    toolchain = manifest.get("toolchain")
    channel = toolchain.get("channel") if isinstance(toolchain, dict) else None
    return (
        channel
        if isinstance(channel, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", channel)
        else ""
    )


def distribution_plan(source):
    selected = distribution.load_plan(source)
    packaging = selected.pop("nuget", None)
    if not selected or selected.keys() - set(PLATFORMS):
        raise ValueError(f"Declare distribution commands under {' or '.join(PLATFORMS)}")
    if packaging is not None:
        if (
            set(selected) != set(PLATFORMS)
            or not has_dotnet_pin(source)
            or not builds_xcframeworks(source, "macos")
        ):
            raise ValueError(
                "Combined NuGet checks require both platforms, global.json and a native declaration"
            )
        if (script := packaging.get("pack")) is not None and not re.fullmatch(
            r"distribution/[a-z][a-z0-9_]*\.py", script
        ):
            raise ValueError("nuget.pack must select a Python file in distribution/")
        selected["nuget"] = packaging
    return selected


def workflow_plan(source, plan, pin, *, windows_on_arm=False):
    combined = "nuget" in plan
    if windows_on_arm and not combined:
        raise ValueError("Windows on Arm requires a combined NuGet distribution plan")
    hosted_windows = any(
        command[:2] == ["sdk-tooling", "windows"] for command in plan.get("windows", ())
    )
    return {
        "revision": pin,
        "platforms": json.dumps(
            ["windows"] if combined else [platform for platform in PLATFORMS if platform in plan]
        ),
        "dotnet": str("windows" in plan and has_dotnet_pin(source)).lower(),
        "xcframeworks": str("macos" in plan and builds_xcframeworks(source, "macos")).lower(),
        "nuget": str(combined).lower(),
        "windows-cbindgen": (
            exact_cbindgen_pin(mise_configuration(source).get("tools")) if hosted_windows else ""
        ),
        "windows-rust": windows_rust_pin(source) if hosted_windows else "",
    }


def execute(source, platform, commands, env, temp, tooling, *, xcframework_output=None):
    if platform == "windows" and env.get("RUNNER_TEMP"):
        # Cargo clones can contain macOS framework paths even on Windows.
        env = dict(env, TMPDIR=env["RUNNER_TEMP"])
    prefix = ()
    try:
        sdk_cli = pinned_cli(tooling)
    except ValueError:
        raise ValueError("Pinned SDK Tooling must provide ci/run_sdk_tooling.py") from None
    if xcframework_output is not None:
        archive_cli = pinned_cli(Path(__file__).resolve().parents[1])
    if platform == "macos" and (source / "mise.toml").is_file():
        run(source, env, "mise", "trust", "mise.toml")
        run(source, env, "mise", "install")
        prefix = ("mise", "exec", "--")
        # Set it for the run environment so Make still sees it inside mise tasks.
        env = dict(env, SDK_TOOLING=adapters.make_tooling_command(sdk_cli))

    launchers = {"sdk-tooling": lambda *arguments: [*sdk_cli, *arguments]}
    if platform == "windows":
        launchers["python"] = lambda *arguments: [sys.executable, *arguments]
    for argv in commands:
        command = distribution.expand_command(argv, temp=temp, tooling=tooling)
        run(source, env, *prefix, *distribution.resolve_command(command, launchers))

    if xcframework_output is None:
        return

    # Installed Rust and C fixture checks above require the exact committed
    # source tree. Rebuild only after those checks finish in the CI checkout.
    run(
        source,
        env,
        *prefix,
        "rustup",
        "target",
        "add",
        "aarch64-apple-darwin",
        "x86_64-apple-darwin",
    )
    if ["cargo", "fetch", "--locked"] not in commands:
        run(source, env, *prefix, "cargo", "fetch", "--locked")
    run(source, env, *prefix, *sdk_cli, "xcframework")
    if (source / "Package.swift").is_file():
        run(source, env, *prefix, "make", "test")
        run(source, env, *prefix, *sdk_cli, "swift-consumer", "--distribution")

    # The dispatcher owns the archive format. Its verifier uses the exact
    # producer revision that generated the framework and receipt.
    run(
        source,
        env,
        *prefix,
        *archive_cli,
        "xcframework-archive",
        "--output",
        str(xcframework_output),
        "--revision",
        env["GITHUB_SHA"],
        "--producer",
        str(tooling),
    )


def check_dotnet_version(source, env, *, dotnet=None, macos_rid=None):
    config = distribution.ordinary_file(source.resolve(), "global.json")
    version = dotnet_tools.pinned_sdk_version(config.parent)
    dotnet = dotnet or shutil.which("dotnet", path=env.get("PATH"))
    if not dotnet:
        raise ValueError("Install the SDK's exact .NET version before checking its package")
    selected_rid = None
    if macos_rid is None:
        selected_version = run(source, env, dotnet, "--version", stdout=subprocess.PIPE).strip()
    else:
        selected_version, selected_rid = check_options.macos_dotnet_sdk(dotnet, cwd=source, env=env)
    if selected_version != version:
        raise ValueError("Install the SDK's exact .NET version before checking its package")
    if selected_rid != macos_rid:
        raise ValueError(
            f"The selected .NET executable must report {macos_rid}, found {selected_rid}"
        )
    return dict(env, DOTNET_BIN=dotnet)


def macos_x64_environment(source, env, dotnet):
    if sys.platform != "darwin" or not dotnet.is_absolute() or not dotnet.is_file():
        raise ValueError("Select a separate absolute macOS x64 .NET executable")
    dotnet = dotnet.resolve(strict=True)
    env = dict(
        env,
        DOTNET_ROOT=str(dotnet.parent),
        DOTNET_ROOT_X64=str(dotnet.parent),
        DOTNET_HOST_PATH=str(dotnet),
    )
    return check_dotnet_version(source, env, dotnet=str(dotnet), macos_rid="osx-x64")


def require_windows_host(expected):
    machines = {"x64": "amd64", "arm64": "arm64"}
    if sys.platform != "win32" or machine().casefold() != machines[expected]:
        raise ValueError(f"NuGet consumer requires a native Windows {expected} worker")


def artifact_packages(directory, *, extra=()):
    if directory.resolve() != directory or not directory.is_dir():
        raise ValueError("Combined NuGet artifact must use ordinary directories")
    entries = {entry.name for entry in directory.iterdir()}
    packages = sorted(name for name in entries if name.endswith(".nupkg"))
    distribution.validate_package_names(packages)
    if entries != set(packages) | {name + ".json" for name in packages} | set(extra):
        raise ValueError("Combined NuGet artifact contains unexpected or missing members")
    return tuple(directory / name for name in packages)


def artifact_snapshot(artifact):
    dependencies = artifact / "dependencies"
    has_dependencies = dependencies.exists() or dependencies.is_symlink()
    primary = artifact_packages(artifact, extra=("dependencies",) if has_dependencies else ())
    if len(primary) != 1:
        raise ValueError("Combined NuGet artifact must contain exactly one primary package")
    packages = primary + (artifact_packages(dependencies) if has_dependencies else ())
    distribution.validate_package_names([path.name for path in packages])
    return {
        package: nuget.package_snapshot(package, runtimes=distribution.DEFAULT_NUGET_RUNTIMES)
        for package in packages
    }


def artifact_digest(snapshot):
    if len(snapshot) == 1:
        return next(iter(snapshot.values()))[0]
    # The primary is first; dependencies are sorted by filename on every host.
    members = [
        (package.name, checksum, hashlib.sha256(receipt).hexdigest())
        for package, (checksum, receipt) in snapshot.items()
    ]
    return hashlib.sha256(json.dumps(members, separators=(",", ":")).encode("ascii")).hexdigest()


def consume_package(
    source, env, sdk_cli, artifact, *, expected, windows_host=None, macos_x64_env=None
):
    snapshot = artifact_snapshot(artifact)
    checksum = artifact_digest(snapshot)
    if checksum != expected:
        raise ValueError("Combined NuGet artifact differs from its accepted digest")
    return _consume_accepted_package(
        source,
        env,
        sdk_cli,
        artifact,
        snapshot,
        checksum,
        windows_host=windows_host,
        macos_x64_env=macos_x64_env,
    )


def _consume_accepted_package(
    source, env, sdk_cli, artifact, snapshot, checksum, *, windows_host=None, macos_x64_env=None
):
    primary, *dependencies = snapshot
    target = ()
    if windows_host is not None:
        require_windows_host(windows_host)
        target = ("--windows-architecture", "x64")
    arguments = [argument for path in dependencies for argument in ("--dependency", str(path))]
    environments = (env,) if macos_x64_env is None else (env, macos_x64_env)
    # Recheck every consumer boundary against the same accepted bytes.
    for index, selected in enumerate(environments):
        if index:
            print("Check the same NuGet artifact with macOS x64 .NET", flush=True)
        run(source, selected, *sdk_cli, "nuget-consumer", str(primary), *arguments, *target)
        try:
            final = artifact_snapshot(artifact)
        except (ValueError, OSError) as error:
            raise ValueError(
                "Combined NuGet artifact changed during consumer acceptance"
            ) from error
        if final != snapshot:
            raise ValueError("Combined NuGet package or receipt changed during consumer acceptance")
        print(f"Verified identical NuGet artifact bytes: {primary.name} sha256:{checksum}")
    return checksum


def pack_combined_nuget(source, env, sdk_cli, packaging, output, *, macos_x64_env=None):
    if output.exists() or output.is_symlink() or output.is_relative_to(source):
        raise ValueError("NuGet artifact output must be a new directory outside the SDK checkout")
    prefix = ("mise", "exec", "--") if (source / "mise.toml").is_file() else ()
    command = (
        ("python", packaging["pack"]) if "pack" in packaging else ("distribution", "pack-nuget")
    )
    with temporary_workspace(output.parent, prefix="nuget-candidate-") as directory:
        stage = directory.resolve() / "package"
        stage.mkdir()
        result = stage / "package-name"
        names = distribution.run_nuget_packer(
            partial(run, source, env, *prefix, *sdk_cli, *command),
            distribution.DEFAULT_NUGET_RUNTIMES,
            result,
        )
        result.unlink()
        if len(names) > 1:
            (stage / "dependencies").mkdir()
        primary, *dependencies = names
        snapshot = {}
        for index, name in enumerate((primary, *sorted(dependencies))):
            built = source / ".native-build/packages" / name
            candidate = (stage / "dependencies" if index else stage) / name
            snapshot[candidate] = nuget.package_snapshot(
                built, runtimes=distribution.DEFAULT_NUGET_RUNTIMES, staged=candidate
            )
        checksum = artifact_digest(snapshot)
        _consume_accepted_package(
            source, env, sdk_cli, stage, snapshot, checksum, macos_x64_env=macos_x64_env
        )
        if output.exists() or output.is_symlink():
            raise ValueError("Combined NuGet artifact output appeared during consumer acceptance")
        stage.rename(output)
    return checksum


def write_output(**values):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for name, value in values.items():
            print(f"{name}={value}", file=output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("identity", "plan", *PLATFORMS, "nuget-consume"))
    parser.add_argument("sdk")
    parser.add_argument("revision")
    parser.add_argument(
        "--windows-on-arm", action="store_true", help="Require an Arm consumer plan"
    )
    parser.add_argument("--windows-host", choices=("x64", "arm64"), help="Require a Windows host")
    parser.add_argument("--tooling", type=Path)
    parser.add_argument("--nuget-artifact", type=Path, help="Combined NuGet artifact directory")
    parser.add_argument("--nuget-sha256", help="Digest of the NuGet artifact accepted on macOS")
    parser.add_argument(
        "--macos-x64-dotnet",
        type=Path,
        help="Also verify the package with a separate macOS x64 .NET",
    )
    parser.add_argument(
        "--xcframework-output",
        type=Path,
        help="Build, check and archive XCFrameworks from the disposable macOS SDK checkout",
    )
    parser.add_argument("--tooling-repository", default=os.environ.get("GITHUB_REPOSITORY"))
    args = parser.parse_args(argv)
    repository = args.tooling_repository or ""
    owner = repository.partition("/")[0]
    sdk_repository = f"{owner}/{args.sdk}"
    if (
        not adapters.GITHUB_REPOSITORY.fullmatch(repository)
        or not adapters.GITHUB_REPOSITORY.fullmatch(sdk_repository)
        or ".." in sdk_repository
        or sdk_repository.endswith(".git")
        or not REVISION.fullmatch(args.revision)
        or repository.casefold() == sdk_repository.casefold()
    ):
        parser.error("Specify a repository in the tooling owner and its full lowercase Git SHA")
    if args.xcframework_output is not None and args.mode != "macos":
        parser.error("--xcframework-output requires the macos distribution mode")
    if args.windows_on_arm and args.mode != "plan":
        parser.error("--windows-on-arm applies only when reading the plan")
    if args.windows_host is not None and args.mode != "nuget-consume":
        parser.error("--windows-host applies only when consuming an accepted package")
    if args.mode == "nuget-consume":
        if args.nuget_artifact is None:
            parser.error("NuGet consumption requires --nuget-artifact")
        if not SHA256.fullmatch(args.nuget_sha256 or ""):
            parser.error("NuGet consumption requires --nuget-sha256 from macOS acceptance")
    elif args.nuget_sha256 is not None:
        parser.error("--nuget-sha256 applies only when consuming an accepted package")
    elif args.nuget_artifact is not None and args.xcframework_output is None:
        parser.error("Packing during macOS distribution requires --xcframework-output")
    if args.macos_x64_dotnet is not None and (args.nuget_artifact is None or args.mode != "macos"):
        parser.error("--macos-x64-dotnet requires macOS NuGet packing")
    if args.mode == "identity":
        write_output(repository=sdk_repository)
        return

    source = Path.cwd().resolve()
    env = child_environment(args.revision)
    verify_checkout(source, args.revision, sdk_repository, env, require_main=True)
    plan = distribution_plan(source)
    pin = tooling_revision(source, repository)
    if args.mode == "plan":
        write_output(**workflow_plan(source, plan, pin, windows_on_arm=args.windows_on_arm))
        return

    plan_mode = "nuget" if args.mode == "nuget-consume" else args.mode
    if plan_mode not in plan:
        parser.error("SDK distribution configuration does not declare this platform")
    if args.xcframework_output is not None and not builds_xcframeworks(source, args.mode):
        parser.error("--xcframework-output requires a native SDK declaration")
    if args.tooling is None:
        parser.error("Distribution checks require --tooling with the pinned checkout")
    tooling = args.tooling.resolve(strict=True)
    verify_checkout(tooling, pin, repository, env)
    artifact = None
    macos_x64_env = None
    if args.nuget_artifact is not None:
        if "nuget" not in plan:
            parser.error("SDK distribution configuration does not declare combined NuGet packages")
        artifact = args.nuget_artifact.absolute()
        if artifact.is_symlink():
            raise ValueError("Combined NuGet artifact must be an ordinary directory")
        artifact = artifact.resolve()
        sdk_cli = pinned_cli(tooling)
        macos_rid = "osx-arm64" if args.macos_x64_dotnet is not None else None
        env = check_dotnet_version(source, env, macos_rid=macos_rid)
        if args.macos_x64_dotnet is not None:
            macos_x64_env = macos_x64_environment(source, env, args.macos_x64_dotnet)
            # Both .NET executables are provisioned and verified by this point.
            disabled = env.get("MISE_DISABLE_TOOLS", "")
            if "dotnet" not in disabled.split(","):
                env["MISE_DISABLE_TOOLS"] = f"{disabled},dotnet" if disabled else "dotnet"
    if args.mode == "nuget-consume":
        consume_package(
            source,
            env,
            sdk_cli,
            artifact,
            expected=args.nuget_sha256,
            windows_host=args.windows_host,
        )
        return
    with temporary_workspace(env.get("RUNNER_TEMP"), prefix="sdk-distribution-") as work:
        execute(
            source,
            args.mode,
            plan[args.mode],
            env,
            work.resolve(),
            tooling,
            xcframework_output=args.xcframework_output,
        )
    if artifact is not None:
        checksum = pack_combined_nuget(
            source, env, sdk_cli, plan["nuget"], artifact, macos_x64_env=macos_x64_env
        )
        if os.environ.get("GITHUB_OUTPUT"):
            write_output(sha256=checksum)


if __name__ == "__main__":
    main()
