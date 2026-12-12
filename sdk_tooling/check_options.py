"""Select the host and target for C and .NET checks."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import windows
from .workspaces import temporary_workspace


def select_dotnet_host(env, target):
    if sys.platform == "win32":
        host = windows.host_architecture()
        architecture = target or host
        return windows.target_dotnet(host, architecture, env), architecture, host != architecture
    if target is not None:
        raise ValueError("--windows-architecture requires a Windows host")
    executable = shutil.which(env.get("DOTNET_BIN") or "dotnet", path=env.get("PATH", os.defpath))
    if not executable:
        raise ValueError("Install .NET 10 or provide DOTNET_BIN")
    # Freeze the invocation directory without dereferencing a tool shim.
    return str(Path(executable).absolute()), None, False


def macos_dotnet_sdk(dotnet, *, cwd, env):
    """Read the selected macOS .NET SDK version and portable runtime identifier."""
    if sys.platform != "darwin":
        raise ValueError("The macOS .NET SDK check requires macOS")
    with temporary_workspace(None, prefix="sdk-runtime-") as scratch:
        project = scratch / "SdkRuntime.proj"
        # Import from the selected MSBuild SDK without evaluating checkout projects.
        project.write_text(
            "<Project>\n"
            '  <Import Project="$(MSBuildToolsPath)/Microsoft.NETCoreSdk.BundledVersions.props" />\n'
            "</Project>\n",
            encoding="utf-8",
        )
        output = subprocess.check_output(
            [
                str(dotnet),
                "msbuild",
                project,
                "-nologo",
                "-noAutoResponse",
                "-getProperty:NETCoreSdkVersion,NETCoreSdkPortableRuntimeIdentifier",
            ],
            cwd=cwd,
            env=env,
            text=True,
        )
    values = json.loads(output)["Properties"]
    runtime = values["NETCoreSdkPortableRuntimeIdentifier"]
    if runtime not in {"osx-arm64", "osx-x64"}:
        raise ValueError("Select a macOS arm64 or x64 .NET SDK")
    return values["NETCoreSdkVersion"], runtime


def macos_dotnet_rid(dotnet, *, cwd, env):
    """Read the selected SDK's portable runtime identifier on macOS."""
    return macos_dotnet_sdk(dotnet, cwd=cwd, env=env)[1]


def add_windows_architecture_argument(parser):
    parser.add_argument(
        "--windows-architecture",
        choices=tuple(windows.MSVC_TARGETS),
        help="Windows fixture target. x64 can run under emulation on ARM64",
    )


def windows_x64_options(argv, *, windows_x64):
    if not windows_x64:
        return argv
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--windows-architecture", choices=("x64",))
    args, remaining = parser.parse_known_args(argv)
    if sys.platform == "win32":
        remaining.extend(("--windows-architecture", "x64"))
    elif args.windows_architecture is not None:
        parser.error("--windows-architecture requires Windows")
    return remaining
