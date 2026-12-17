"""Launch SDK-owned Windows acceptance with isolated tool and evidence paths."""

import os
import re
import subprocess
import sys
from contextlib import nullcontext
from functools import partial
from pathlib import Path

from . import c_headers, vm_environment, windows, windows_delivery
from .adapters import mise_configuration, python_command
from .workspaces import temporary_workspace


def exact_cbindgen_pin(tools):
    """Select the same exact generator version for cache setup and execution."""
    pin = tools.get("cargo:cbindgen") if isinstance(tools, dict) else None
    version = pin.get("version") if isinstance(pin, dict) else pin
    if isinstance(version, str) and re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?", version
    ):
        return version
    return ""


def _cbindgen_pin(root):
    version = exact_cbindgen_pin(mise_configuration(root).get("tools"))
    if not version:
        raise ValueError("Pin the exact cargo:cbindgen version in SDK mise.toml")
    return version


def _install_cbindgen(tools, version, *, cwd, env, cargo=("cargo",), target=()):
    subprocess.run(
        [
            *cargo,
            "install",
            "--locked",
            "--version",
            f"={version}",
            "--root",
            tools,
            *target,
            "cbindgen",
        ],
        cwd=cwd,
        env=env,
        check=True,
    )


def _cached_cbindgen(temp, version):
    executable = temp / "sdk-cbindgen" / version / "bin/cbindgen.exe"
    if executable.resolve() != executable:
        raise ValueError("Use an ordinary cached cbindgen executable path")
    return executable


def prepare_cbindgen_cache(temp, version, rust, *, warm):
    """Populate the hosted cache before executing any candidate SDK code."""
    if sys.platform != "win32":
        raise ValueError("The hosted cbindgen cache requires Windows")
    temp = temp.resolve(strict=True)
    executable = _cached_cbindgen(temp, version)
    env = dict(os.environ)
    if not warm:
        executable.unlink(missing_ok=True)
        target = windows.MSVC_TARGETS["x64"]
        toolchain = f"{rust}-{target}"
        subprocess.run(
            [
                "rustup",
                "toolchain",
                "install",
                toolchain,
                "--profile",
                "minimal",
                "--no-self-update",
            ],
            cwd=temp,
            env=env,
            check=True,
        )
        _install_cbindgen(
            executable.parent.parent,
            version,
            cwd=temp,
            env=env,
            cargo=("cargo", f"+{toolchain}"),
            target=("--target", target),
        )
    windows.require_pe_machine(executable, "x64")
    installed = subprocess.check_output(
        [executable, "--version"], cwd=temp, env=env, text=True
    ).strip()
    if installed != f"cbindgen {version}":
        raise ValueError("Cached cbindgen version differs from the SDK pin")


def run(sdk_root, command):
    if sys.platform != "win32":
        raise SystemExit("Windows SDK acceptance requires Windows.")
    if not command:
        raise SystemExit("Specify 'windows accept' or an SDK-owned Windows acceptance script.")

    if command[0] == "accept":
        if len(command) != 1:
            raise SystemExit("'windows accept' reads options from sdk-tooling.toml.")
        accept = partial(windows_delivery.accept_manifest, sdk_root)
    else:
        accept = partial(
            subprocess.run, python_command(sdk_root, *command), cwd=sdk_root, check=True
        )

    env = dict(os.environ)
    runner_temp = env.get("RUNNER_TEMP")
    hosted = runner_temp is not None
    temp = Path(runner_temp) if hosted else None
    if hosted and (not temp.is_absolute() or not temp.is_dir()):
        raise SystemExit("Set RUNNER_TEMP to an absolute runner temporary directory.")
    cache_requested = env.pop("SDK_TOOLING_HOSTED_CBINDGEN_CACHE", None) == "true"
    # Pinned SDK fixtures can still consult this older artifact path.
    env.pop("NAVI_CI_ARTIFACTS", None)
    artifacts = None if hosted else vm_environment.artifacts_dir(env)
    workspace = nullcontext(temp) if hosted else temporary_workspace(None, prefix="sdk-windows-")
    with workspace as work:
        vm_environment.set_value(
            env, vm_environment.Variable.ARTIFACTS_DIR, artifacts or work / "sdk-acceptance"
        )
        _run_acceptance(sdk_root, accept, env, work, use_cache=hosted and cache_requested)


def _run_acceptance(sdk_root, accept, env, temp, *, use_cache):
    _, products = c_headers.generated_declarations(sdk_root)
    if not products:
        accept(env=env)
        return

    version = _cbindgen_pin(sdk_root)
    installation = (
        nullcontext(_cached_cbindgen(temp.resolve(), version).parent.parent)
        if use_cache
        else temporary_workspace(temp, prefix="sdk-cbindgen-")
    )
    with installation as tools:
        cbindgen = tools / "bin/cbindgen.exe"
        if not use_cache:
            _install_cbindgen(tools, version, cwd=sdk_root, env=env)
        if not cbindgen.is_file() or cbindgen.resolve() != cbindgen:
            raise ValueError("Expected the pinned cbindgen executable")
        env = dict(env, PATH=os.pathsep.join(filter(None, (str(cbindgen.parent), env.get("PATH")))))
        accept(env=env)
