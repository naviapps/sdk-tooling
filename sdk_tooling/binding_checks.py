"""Check SDK binding code against its accepted native libraries."""

import argparse
import os
import subprocess
import sys
import tomllib
from pathlib import Path

from . import artifacts, c_compiler, c_headers, windows
from . import dotnet as dotnet_tools
from .adapters import tooling_command
from .check_options import (
    add_windows_architecture_argument,
    select_dotnet_host,
    windows_x64_options,
)
from .dotnet import subprocess_environment
from .sdk_checks import _boolean, _inside, _section
from .workspaces import temporary_workspace

KINDS = ("c", "dotnet")


def command(kind, *arguments, root=None):
    return tooling_command("check-binding", kind, *arguments, root=root)


def _fixture_parser(kind):
    parser = argparse.ArgumentParser(prog=f"sdk-tooling check-binding {kind}")
    if kind == "c":
        parser.description = "Compile and execute this SDK's C ownership fixture."
        parser.add_argument("--library", type=Path, help="Accepted framework Mach-O or Windows DLL")
    else:
        parser.description = "Run this SDK's managed fixture against accepted native bytes."
        parser.add_argument("--native-root", type=Path, help="Directory containing the Windows DLL")
        parser.add_argument(
            "--package-source", action="append", default=[], help="Private/local NuGet source"
        )
    add_windows_architecture_argument(parser)
    return parser


def check_c(*, source, include_dirs, library, work_parent, argv=None):
    args = _fixture_parser("c").parse_args(argv)
    host = windows.host_architecture() if sys.platform == "win32" else None
    if args.windows_architecture and host is None:
        raise ValueError("--windows-architecture requires a Windows host")
    architecture = args.windows_architecture or host
    if not windows.supports_target(host, architecture):
        raise ValueError("The C fixture requires a matching native Windows host or x64 emulation")
    library = (args.library or Path(library)).resolve(strict=True)
    work_parent = Path(work_parent).resolve()
    work_parent.mkdir(parents=True, exist_ok=True)
    with temporary_workspace(work_parent, prefix="c-consumer-") as work:
        if architecture:
            import_library = library.with_suffix(".dll.lib")
            if not import_library.is_file():
                raise ValueError("The accepted DLL's MSVC import library is required")
            staged = artifacts.stage_native(library, work / library.name)
            windows.require_pe_machine(staged, architecture)
            env, tools = windows.native_msvc_environment(
                host, target_architecture=args.windows_architecture
            )
            executable = work / "abi.exe"
            compiler_options = {
                "compiler": (tools / "cl.exe",),
                "style": "msvc",
                "libraries": (import_library,),
            }
        elif sys.platform == "darwin":
            env = dict(os.environ)
            framework = next(
                (path for path in library.parents if path.suffix == ".framework"), None
            )
            rpath = framework.parent if framework else library.parent
            executable = work / "abi"
            compiler_options = {
                "compiler": ("xcrun", "clang"),
                "libraries": (library,),
                "flags": ("-Xlinker", "-rpath", "-Xlinker", str(rpath)),
            }
        else:
            raise ValueError("C acceptance requires native macOS or Windows")
        c_compiler.compile_c(
            source,
            output=executable,
            standard="c11",
            include_dirs=include_dirs,
            env=env,
            cwd=work,
            **compiler_options,
        )
        if architecture:
            windows.require_pe_machine(executable, architecture)
            env["PATH"] = str(library.parent) + os.pathsep + env.get("PATH", "")
        subprocess.run([str(executable)], cwd=work, env=env, check=True)
    if host != architecture:
        print("Windows x64 C fixture passed under emulation on ARM64.")


def _managed_assembly(output, dotnet, project, *, configuration, properties, cwd, env, build_root):
    target = output["TargetPath"]
    if not target and "net10.0" in output["TargetFrameworks"].split(";"):
        # Preserve the selected .NET 10 fixture for an existing multi-target project.
        target = dotnet_tools.run_command(
            [
                dotnet,
                "msbuild",
                project,
                "-getProperty:TargetPath",
                f"-p:Configuration={configuration}",
                "-p:TargetFramework=net10.0",
                *dotnet_tools.msbuild_properties(properties),
            ],
            cwd=cwd,
            env=env,
            runner=None,
            stdout=subprocess.PIPE,
            text=True,
        ).stdout.rstrip("\r\n")
    assembly = Path(target)
    if (
        not assembly.is_absolute()
        or assembly.suffix.lower() != ".dll"
        or not assembly.resolve().is_relative_to(build_root)
        or not assembly.is_file()
    ):
        raise ValueError(
            f"Expected a built .NET fixture assembly inside its output root: {project}"
        )
    return assembly.resolve()


def check_dotnet(
    *, project, nuget_config, framework, library_name, windows_root, work_parent, cwd, argv=None
):
    args = _fixture_parser("dotnet").parse_args(argv)
    if sys.platform not in ("darwin", "win32"):
        raise ValueError("Managed native acceptance requires macOS or Windows")
    env = subprocess_environment()
    env["DOTNET_CLI_UI_LANGUAGE"] = "en"
    dotnet, architecture, emulated = select_dotnet_host(env, args.windows_architecture)
    project = Path(project).resolve()
    work_parent = Path(work_parent).resolve()
    work_parent.mkdir(parents=True, exist_ok=True)
    with temporary_workspace(work_parent, prefix="managed-consumer-") as work:
        env["NUGET_PACKAGES"] = str(work / "packages")
        configuration = "Release"
        properties = {"UseSharedCompilation": "false"}
        build_root = Path(cwd).resolve()
        frozen_digest = None
        if architecture is not None:
            build_root = work.resolve() / "app"
            properties["BaseOutputPath"] = str(build_root) + os.sep
            library = (args.native_root or Path(windows_root) / f"win-{architecture}") / (
                library_name + ".dll"
            )
        if args.windows_architecture is not None:
            # Freeze the exact DLL before restoring packages or compiling the fixture.
            frozen = work / "native" / library.name
            frozen_digest = artifacts.stage_file(library, frozen)
            library = frozen
            windows.require_pe_machine(library, architecture)
            rid = f"win-{architecture}"
            properties.update(RuntimeIdentifier=rid, UseAppHost="false")
        output = dotnet_tools.build_managed(
            dotnet,
            project,
            env=env,
            cwd=cwd,
            nuget_config=nuget_config,
            sources=args.package_source,
            configuration=configuration,
            properties=properties,
            verify_style=True,
            output_properties=("TargetPath", "TargetFrameworks"),
        )
        assembly = _managed_assembly(
            output,
            dotnet,
            project,
            configuration=configuration,
            properties=properties,
            cwd=cwd,
            env=env,
            build_root=build_root,
        )
        if architecture is None:
            artifacts.stage_native(framework, work / ("lib" + library_name + ".dylib"))
            env["DYLD_LIBRARY_PATH"] = str(work)
        else:
            # Windows resolves the native dependency beside the disposable managed build.
            destination = assembly.with_name(library.name)
            if frozen_digest is None:
                artifacts.stage_native(library, destination)
            else:
                # Move the owned snapshot within the workspace and retain its original digest.
                if library.is_symlink() or not library.is_file() or destination.is_symlink():
                    raise ValueError("Native staging requires ordinary DLL files")
                library.replace(destination)
                if destination.is_symlink() or artifacts.file_sha256(destination) != frozen_digest:
                    raise ValueError("Native staging changed the accepted artifact bytes")
        subprocess.run([dotnet, str(assembly)], cwd=cwd, env=env, check=True)
    if emulated:
        print("Windows x64 managed fixture passed under emulation on ARM64.")


def _framework(root):
    paths = _section(root, "rust_c")
    framework = _inside(root, paths["c"]["framework"], "rust_c.c.framework")
    if framework.suffix != ".framework":
        raise ValueError("rust_c.c.framework must select a framework bundle")
    return framework / framework.stem


def run_check(kind, *, root, argv):
    root = Path(root).resolve(strict=True)
    config = _section(root, "bindings")
    argv = windows_x64_options(
        argv, windows_x64=_boolean(config.get("windows_x64", False), "bindings.windows_x64")
    )
    work = root / ".native-build"

    ffi = _inside(root, config.get("ffi", "crates/ffi"), "bindings.ffi")
    if kind == "c":
        source = _inside(root, config.get("abi_fixture"), "bindings.abi_fixture")
        c_headers.prepare_generated(root)
        check_c(
            source=source,
            include_dirs=(ffi / "include",),
            library=_framework(root),
            work_parent=work,
            argv=argv,
        )
        print(f"{root.name} C ABI fixture passed.")
        return

    manifest = tomllib.loads((ffi / "Cargo.toml").read_text(encoding="utf-8"))
    name = manifest["package"]["name"].replace("-", "_")
    check_dotnet(
        project=_inside(root, config.get("dotnet_project"), "bindings.dotnet_project"),
        nuget_config=_inside(
            root,
            config.get("nuget_config", "bindings/dotnet/NuGet.Config"),
            "bindings.nuget_config",
        ),
        framework=_framework(root) if sys.platform == "darwin" else None,
        library_name=manifest.get("lib", {}).get("name", name),
        windows_root=work / "windows",
        work_parent=work / "managed",
        cwd=root,
        argv=argv,
    )


def _dispatch(args, *, root):
    if any(option in ("-h", "--help") for option in args.options):
        _fixture_parser(args.kind).parse_args(args.options)
    run_check(args.kind, root=root, argv=args.options)


def add_commands(commands):
    parser = commands.add_parser("check-binding", help="Run an SDK's C ABI or .NET binding fixture")
    parser.add_argument("kind", choices=KINDS)
    parser.add_argument(
        "options", nargs=argparse.REMAINDER, help="Arguments for the selected fixture"
    )
    parser.set_defaults(handler=_dispatch)
