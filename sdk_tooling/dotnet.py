"""Run, build, pack and verify restored .NET projects."""

import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import deque
from contextlib import ExitStack
from pathlib import Path

from .workspaces import temporary_workspace

# The .NET SDK can append machine-local sources and caches after reading NuGet.Config.
DISABLE_IMPLICIT_RESTORE = {
    "DisableImplicitLibraryPacksFolder": "true",
    "DisableImplicitNuGetFallbackFolder": "true",
}

RESTORE_OVERRIDES = {
    *(name.casefold() for name in DISABLE_IMPLICIT_RESTORE),
    "nuget_fallback_packages",
    "nuget_packages",
    "nugetpackagefolders",
    "nugetpackageroot",
    "restoreadditionalprojectfallbackfolders",
    "restoreadditionalprojectsources",
    "restoreconfigfile",
    "restorefallbackfolders",
    "restorepackagespath",
    "restoresources",
}


def isolated_restore_settings(env, cache):
    """Use explicit restore sources and a caller-owned fresh package cache."""
    clean = {key: value for key, value in env.items() if key.casefold() not in RESTORE_OVERRIDES}
    cache = str(cache)
    # An empty fallback setting re-enables the folders from NuGet.Config.
    return clean, {
        **DISABLE_IMPLICIT_RESTORE,
        "RestorePackagesPath": cache,
        "RestoreFallbackFolders": cache,
        "RestoreAdditionalProjectSources": "",
        "RestoreAdditionalProjectFallbackFolders": "",
        "RestoreNoHttpCache": "true",
    }


def pinned_sdk_version(root):
    """Read the exact SDK selected by the checkout's own .NET version file."""
    config = Path(root) / "global.json"
    try:
        sdk = json.loads(config.read_bytes())["sdk"]
        version = sdk["version"]
        if (
            sdk.get("rollForward") == "disable"
            and isinstance(version, str)
            and re.fullmatch(
                r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9]+(?:[.-][a-zA-Z0-9]+)*)?", version
            )
        ):
            return version
    except (KeyError, OSError, TypeError, ValueError):
        pass
    raise ValueError("Declare an exact .NET SDK version with rollForward=disable in global.json")


def subprocess_environment(environment=None):
    return dict(
        os.environ if environment is None else environment,
        DOTNET_CLI_TELEMETRY_OPTOUT="1",
        DOTNET_NOLOGO="1",
        DOTNET_CLI_USE_MSBUILD_SERVER="0",
        MSBUILDDISABLENODEREUSE="1",
    )


def run_command(argv, *, cwd, env, runner, **options):
    """Run an explicit .NET command, preserving the caller's environment."""
    return (runner or subprocess.run)(
        [str(value) for value in argv], cwd=cwd, env=dict(env), check=True, **options
    )


def msbuild_value(value):
    """Pass literal values through MSBuild's command-line property parser."""
    return str(value).replace("%", "%25").replace(",", "%2C").replace(";", "%3B")


def msbuild_properties(properties):
    return [f"-p:{name}={msbuild_value(value)}" for name, value in (properties or {}).items()]


def restore_arguments(dotnet, project, *, nuget_config=None, sources=(), properties=None):
    command = [dotnet, "restore", project]
    if nuget_config is not None:
        command += ["--configfile", msbuild_value(nuget_config)]
    for source in sources:
        command += ["--source", msbuild_value(source)]
    return [*command, *msbuild_properties(properties)]


def _prepare_managed(
    dotnet,
    project,
    *,
    env,
    cwd,
    properties,
    nuget_config,
    sources,
    runner,
    configuration,
    no_restore=False,
    style_projects=(),
    style_solution=None,
):
    restore = nuget_config is not None or bool(sources) or (style_projects and not no_restore)
    if restore:
        command = restore_arguments(
            dotnet,
            project,
            nuget_config=nuget_config,
            sources=sources,
            properties={"Configuration": configuration, **(properties or {})},
        )
        run_command(command, cwd=cwd, env=env, runner=runner)
    if style_projects:
        _verify_managed(
            dotnet,
            style_projects,
            env=env,
            cwd=cwd,
            properties=properties,
            configuration=configuration,
            runner=runner,
            solution=style_solution,
        )
    return ["--no-restore"] if restore or no_restore else []


def _simple_solution_projects(solution):
    if solution is None or solution.suffix.casefold() != ".slnx":
        return set()
    try:
        root = ET.parse(solution).getroot()
    except (OSError, ET.ParseError):
        return set()
    if root.tag != "Solution" or root.attrib:
        return set()
    projects = set()
    for entry in root:
        # Configuration mappings, folders and other solution settings may change the workspace.
        if entry.tag != "Project" or entry.attrib.keys() != {"Path"} or len(entry):
            return set()
        path = (solution.parent / entry.attrib["Path"]).resolve()
        if path.suffix.casefold() != ".csproj" or path in projects:
            return set()
        projects.add(path)
    return projects


def _verify_managed(
    dotnet, projects, *, env, cwd, properties, configuration, runner, solution=None
):
    """Check restored source and references using the build's MSBuild properties."""
    selected = {"Configuration": configuration, **(properties or {})}
    selected = {name: str(value) for name, value in selected.items()}
    environment = {
        key: value
        for key, value in env.items()
        if key.casefold() not in {name.casefold() for name in selected}
    }
    environment.update({name: msbuild_value(value) for name, value in selected.items()})
    environment.update(DOTNET_CLI_UI_LANGUAGE="en", LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8")
    solution_projects = (
        _simple_solution_projects(solution)
        if selected["Configuration"] in {"Debug", "Release"}
        else set()
    )
    pending = deque((Path(cwd) / project).resolve() for project in projects)
    checked = {}
    while pending:
        project = pending.popleft()
        if project.is_dir():
            candidates = list(project.glob("*.csproj"))
            if len(candidates) != 1:
                raise ValueError("Select one managed project: " + str(project))
            project = candidates[0].resolve()
        if project in checked:
            continue
        checked[project] = None
        print("Checking restored managed source: " + str(project), flush=True)
        evaluation = run_command(
            [
                dotnet,
                "msbuild",
                project,
                "-nologo",
                "-getProperty:" + ",".join(selected),
                "-getItem:ProjectReference",
            ],
            cwd=cwd,
            env=environment,
            runner=runner,
            capture_output=True,
            text=True,
        )
        values = json.loads(evaluation.stdout)
        actual = {name.casefold(): value for name, value in values["Properties"].items()}
        for name, value in selected.items():
            if actual.get(name.casefold()) != value:
                raise ValueError(
                    f"Managed style verification cannot retain {name}={value} in {project}"
                )
        for reference in values["Items"]["ProjectReference"]:
            for name in (
                "AdditionalProperties",
                "GlobalPropertiesToRemove",
                "SetConfiguration",
                "SetPlatform",
                "SetTargetFramework",
            ):
                if reference.get(name):
                    raise ValueError(
                        f"Managed style verification cannot retain reference {name} in {project}"
                    )
            pending.append(Path(reference["FullPath"]).resolve())
        if not solution_projects:
            _format_managed(dotnet, project, cwd=cwd, env=environment, runner=runner)
    if solution_projects:
        workspaces = (solution,) if checked.keys() == solution_projects else checked
        for workspace in workspaces:
            _format_managed(dotnet, workspace, cwd=cwd, env=environment, runner=runner)


def _format_managed(dotnet, workspace, *, cwd, env, runner):
    try:
        result = run_command(
            [
                dotnet,
                "format",
                "style",
                workspace,
                "--no-restore",
                "--verify-no-changes",
                "--severity",
                "info",
                "--diagnostics",
                "IDE0005",
                "IDE0051",
                "IDE0052",
                "IDE0059",
                "IDE0060",
                "--verbosity",
                "normal",
            ],
            cwd=cwd,
            env=env,
            runner=runner,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as error:
        print(error.stdout or "", end="", flush=True)
        print(error.stderr or "", file=sys.stderr, end="", flush=True)
        raise
    print(result.stdout or "", end="", flush=True)
    print(result.stderr or "", file=sys.stderr, end="", flush=True)
    if "Warnings were encountered while loading the workspace" in (
        (result.stdout or "") + (result.stderr or "")
    ):
        raise ValueError("Managed style workspace did not load cleanly: " + str(workspace))


def run_managed(
    dotnet,
    project,
    *,
    env,
    cwd,
    arguments=(),
    properties=None,
    nuget_config=None,
    sources=(),
    runtime=None,
    no_restore=False,
    configuration="Release",
    verify_style=False,
    runner=None,
):
    """Run an SDK project, optionally restoring from explicitly selected sources first.

    verify_style checks the restored source graph before execution. Without
    no_restore it makes the project's normal restore explicit, then disables
    implicit restore for execution. Other callers retain their restore policy.
    """
    properties = dict(properties or {})
    if runtime is not None:
        properties["RuntimeIdentifier"] = runtime
    restore_flags = _prepare_managed(
        dotnet,
        project,
        env=env,
        cwd=cwd,
        properties=properties,
        nuget_config=nuget_config,
        sources=sources,
        configuration=configuration,
        no_restore=no_restore,
        style_projects=(project,) if verify_style else (),
        runner=runner,
    )
    command = [dotnet, "run", "--project", project, "--configuration", configuration]
    command += [*restore_flags, *msbuild_properties(properties)]
    if arguments:
        command += ["--", *arguments]
    return run_command(command, cwd=cwd, env=env, runner=runner)


def build_managed(
    dotnet,
    project,
    *,
    env,
    cwd,
    properties=None,
    nuget_config=None,
    sources=(),
    configuration="Release",
    no_restore=False,
    verify_style=False,
    style_projects=None,
    batch_style=False,
    output_properties=(),
    output_items=(),
    output_targets=(),
    runner=None,
):
    """Build once so a caller can stage native assets before executing an assembly.

    verify_style shares run_managed's restore and source verification policy.
    Pass style_projects to check explicit project files when building a solution.
    Shared references are checked once with the selected configuration and properties.
    Use batch_style with a simple .slnx whose projects have the same inputs when
    loaded through the solution. If the solution does not match the evaluated
    project graph, style checks still run per project.
    Query output properties and items after Build and any requested output targets.
    Property-only queries return a flat mapping; item queries return MSBuild's
    Properties and Items mappings.
    """
    if batch_style and style_projects is None:
        raise ValueError("Batch style verification requires explicit style_projects")
    if style_projects is None:
        style_projects = (project,) if verify_style else ()
    else:
        message = "Select one or more managed project files in style_projects"
        if isinstance(style_projects, (str, bytes, os.PathLike)):
            raise ValueError(message)
        try:
            style_projects = tuple((Path(cwd) / path).resolve() for path in style_projects)
        except TypeError:
            raise ValueError(message) from None
        if not style_projects or any(
            path.suffix.casefold() not in {".csproj", ".fsproj", ".vbproj"} or not path.is_file()
            for path in style_projects
        ):
            raise ValueError(message)
    restore_flags = _prepare_managed(
        dotnet,
        project,
        env=env,
        cwd=cwd,
        properties=properties,
        nuget_config=nuget_config,
        sources=sources,
        configuration=configuration,
        no_restore=no_restore,
        style_projects=style_projects,
        style_solution=(Path(cwd) / project).resolve() if batch_style else None,
        runner=runner,
    )
    command = [dotnet, "build", project, "--configuration", configuration]
    command.extend([*restore_flags, *msbuild_properties(properties)])
    if output_targets or output_properties or output_items:
        command.append("-target:" + ";".join(("Build", *output_targets)))
    if not (output_properties or output_items):
        return run_command(command, cwd=cwd, env=env, runner=runner)
    if output_properties:
        command.append("-getProperty:" + ",".join(output_properties))
    if output_items:
        command.append("-getItem:" + ",".join(output_items))
    # Keep build diagnostics on stderr while reading MSBuild's query result.
    result = run_command(
        command, cwd=cwd, env=env, runner=runner, stdout=subprocess.PIPE, text=True
    )
    if output_items:
        return json.loads(result.stdout)
    # MSBuild emits plain text for a single property and JSON for multiple properties.
    if len(output_properties) == 1:
        return {output_properties[0]: result.stdout.rstrip("\r\n")}
    return json.loads(result.stdout)["Properties"]


def pack_project(
    dotnet,
    project,
    *,
    output,
    env,
    cwd,
    properties=None,
    nuget_config=None,
    sources=(),
    configuration="Release",
    no_build=False,
    no_restore=False,
    runner=None,
):
    """Pack using the project's rules, isolating restores from explicit sources."""
    output = Path(output)
    if not output.is_absolute():
        output = (Path(cwd) / output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with ExitStack() as cleanup:
        if sources:
            cache = cleanup.enter_context(temporary_workspace(None, prefix="nuget-restore-"))
            env, restore = isolated_restore_settings(env, cache.resolve())
            properties = (properties or {}) | restore
        restore_flags = _prepare_managed(
            dotnet,
            project,
            env=env,
            cwd=cwd,
            properties=properties,
            nuget_config=nuget_config,
            sources=sources,
            runner=runner,
            configuration=configuration,
            no_restore=no_restore or no_build,
        )
        command = [dotnet, "pack", project, "--configuration", configuration]
        if no_build:
            command += ["--no-build"]
        command += [
            *restore_flags,
            "--output",
            msbuild_value(output),
            *msbuild_properties(properties),
        ]
        return run_command(command, cwd=cwd, env=env, runner=runner)
