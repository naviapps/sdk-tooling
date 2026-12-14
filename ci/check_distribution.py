#!/usr/bin/env python3
"""Run distribution commands from a verified SDK checkout."""

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from importlib import import_module
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
adapters = import_module("sdk_tooling.adapters")
c_headers = import_module("sdk_tooling.c_headers")
manifest = import_module("sdk_tooling.manifest")
distribution = import_module("sdk_tooling.distribution")
DARWIN_TARGETS = import_module("sdk_tooling.ffi").DARWIN_TARGETS
exact_cbindgen_pin = import_module("sdk_tooling.hosted_windows").exact_cbindgen_pin
git_context = import_module("sdk_tooling.git_context")

REVISION = re.compile(r"[a-f0-9]{40}")
GITHUB_REPOSITORY = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
PLATFORMS = distribution.PLATFORMS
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


def workflow_plan(source, plan, pin):
    hosted_windows = any(
        command[:2] == ["sdk-tooling", "windows"] for command in plan.get("windows", ())
    )
    return {
        "revision": pin,
        "platforms": json.dumps([platform for platform in PLATFORMS if platform in plan]),
        "xcframeworks": str("macos" in plan and builds_xcframeworks(source, "macos")).lower(),
        "windows-cbindgen": (
            exact_cbindgen_pin(adapters.mise_configuration(source).get("tools"))
            if hosted_windows
            else ""
        ),
        "windows-rust": windows_rust_pin(source) if hosted_windows else "",
    }


def execute(source, platform, plan, env, tooling, *, xcframework_output=None):
    if env.get("RUNNER_TEMP"):
        # Keep the producer's disposable workspace on the runner's temporary volume.
        env = dict(env, TMPDIR=env["RUNNER_TEMP"])
    prefix = ()
    try:
        sdk_cli = pinned_cli(tooling)
    except ValueError:
        raise ValueError("Pinned SDK Tooling must provide ci/run_sdk_tooling.py") from None
    if platform != "windows" and (source / "mise.toml").is_file():
        run(source, env, "mise", "trust", "mise.toml")
        run(source, env, "mise", "install")
        prefix = ("mise", "exec", "--")
        # Historical Make targets select this checked-out producer.
        env = dict(env, SDK_TOOLING=adapters.make_tooling_command(sdk_cli))

    # Host setup may have changed the manifest. Check the producer's interpretation
    # against the admitted plan before it executes any SDK command.
    producer_plan = run(source, env, *sdk_cli, "distribution", "plan", stdout=subprocess.PIPE)
    if json.loads(producer_plan) != plan:
        raise ValueError("Pinned SDK Tooling read a different distribution plan")
    run(source, env, *prefix, *sdk_cli, "distribution", "check", "--platform", platform)

    if xcframework_output is None:
        return

    # Historical SDKs test the pristine tracked frameworks before a fresh build.
    # Source-only SDKs can reuse any verified build produced by the distribution plan.
    makefiles = {"GNUmakefile", "Makefile", "makefile"}
    tracked = set(
        run(
            source,
            env,
            "git",
            "ls-tree",
            "--name-only",
            env["GITHUB_SHA"],
            "--",
            "Artifacts",
            "Package.swift",
            "mise.toml",
            *sorted(makefiles),
            stdout=subprocess.PIPE,
        ).splitlines()
    )
    commands = plan[platform]
    # The pinned producer has already performed both steps for historical plans.
    if ["sdk-tooling", "distribution", "prepare-rust"] not in commands:
        for command in (
            ["rustup", "target", "add", *DARWIN_TARGETS],
            ["cargo", "fetch", "--locked"],
        ):
            if command not in commands:
                run(source, env, *prefix, *command)
    build = () if "Artifacts" in tracked else ("--ensure",)
    run(source, env, *prefix, *sdk_cli, "xcframework", *build)
    if "Package.swift" in tracked:
        if tracked & makefiles:
            run(source, env, *prefix, "make", "test")
        elif "mise.toml" in tracked:
            run(source, env, "mise", "run", "--skip-deps", "test")
        else:
            raise ValueError("Swift distribution requires a checked-in mise.toml or Makefile")
        run(source, env, *prefix, *sdk_cli, "swift-consumer", "--distribution")

    # Older producer revisions need the explicit generated-header check.
    if c_headers.has_generated_products(source):
        run(source, env, *prefix, *sdk_cli, "c-headers", "check")
    run(
        source,
        env,
        *prefix,
        *sdk_cli,
        "xcframework-archive",
        "--output",
        str(xcframework_output),
        "--revision",
        env["GITHUB_SHA"],
    )


def write_output(**values):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for name, value in values.items():
            print(f"{name}={value}", file=output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("identity", "plan", *PLATFORMS))
    parser.add_argument("sdk")
    parser.add_argument("revision")
    parser.add_argument("--tooling", type=Path)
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
        not GITHUB_REPOSITORY.fullmatch(repository)
        or not GITHUB_REPOSITORY.fullmatch(sdk_repository)
        or ".." in sdk_repository
        or sdk_repository.endswith(".git")
        or not REVISION.fullmatch(args.revision)
        or repository.casefold() == sdk_repository.casefold()
    ):
        parser.error("Specify a repository in the tooling owner and its full lowercase Git SHA")
    if args.xcframework_output is not None and args.mode != "macos":
        parser.error("--xcframework-output requires the macos distribution mode")
    if args.mode == "identity":
        write_output(repository=sdk_repository)
        return

    source = Path.cwd().resolve()
    env = child_environment(args.revision)
    verify_checkout(source, args.revision, sdk_repository, env, require_main=True)
    plan = distribution.load_plan(source)
    pin = adapters.producer_tooling_revision(source, f"https://github.com/{repository}.git")
    if args.mode == "plan":
        write_output(**workflow_plan(source, plan, pin))
        return

    if args.mode not in plan:
        parser.error("SDK distribution configuration does not declare this platform")
    if args.xcframework_output is not None and not builds_xcframeworks(source, args.mode):
        parser.error("--xcframework-output requires a native SDK declaration")
    if args.tooling is None:
        parser.error("Distribution checks require --tooling with the pinned checkout")
    tooling = args.tooling.resolve(strict=True)
    verify_checkout(tooling, pin, repository, env)
    execute(source, args.mode, plan, env, tooling, xcframework_output=args.xcframework_output)


if __name__ == "__main__":
    main()
