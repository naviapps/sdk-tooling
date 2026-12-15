"""Build and run a C client against a copied framework and its retained receipt."""

import json
import plistlib
import re
import shutil
from contextlib import contextmanager, nullcontext
from pathlib import Path

from ..artifacts import build_lock, files, hashes
from ..c_compiler import compile_c
from ..c_headers import prepare_generated
from ..xcframework import (
    MACHO_INSPECTOR,
    framework_inspector,
    framework_receipt_sessions,
    xcframeworks,
)
from .workspace import _environment, _git, _run, escaping_symlink

_C_FIXTURE = "fixtures/consumers/c/main.c"
_C_RECEIPT = "Artifacts/native-build.json"
_C_DEPENDENCY_TARGET = "sdk-consumer"


@contextmanager
def installed_c_tools(root):
    """Share verification helpers across installed C checks for one SDK checkout."""
    root = Path(root).resolve(strict=True)
    with (
        framework_inspector(cwd=root) as inspector,
        framework_receipt_sessions() as receipt_session,
    ):
        yield root, inspector, receipt_session


def _relative(name):
    path = Path(name)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError("Installed C paths must stay inside their declared roots")
    return path


def _c_file(root, name, suffix, *, directory="."):
    relative = _relative(name)
    source = root / relative
    scope = root / directory
    if source.suffix != suffix or not source.is_relative_to(scope):
        raise ValueError("Select a C fixture in the SDK or a JSON receipt under Artifacts")
    resolved = source.resolve(strict=True)
    if not resolved.is_relative_to(scope) or not resolved.is_file():
        raise ValueError("The C fixture or receipt must resolve to a file inside its declared root")
    return resolved


def _stage_c(root, work, framework, record):
    configuration = record.get("configuration")
    minimum_macos = configuration.get("minimumMacOS") if isinstance(configuration, dict) else None
    if not isinstance(minimum_macos, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", minimum_macos):
        raise ValueError("The native receipt must declare a minimum macOS version")
    source_framework = root / framework
    if source_framework.resolve(strict=True) != root.resolve() / framework:
        raise ValueError("The selected C framework must stay inside its declared SDK path")
    framework_outputs, other_outputs = {}, {}
    for name, digest in record["outputs"].items():
        path = _relative(name)
        if path.as_posix() != name:
            raise ValueError("The native receipt must use canonical output paths")
        if path.is_relative_to(framework):
            installed_name = Path(framework.name) / path.relative_to(framework)
            framework_outputs[installed_name.as_posix()] = digest
        else:
            other_outputs[name] = digest
    if (
        not framework_outputs
        or hashes([root / name for name in other_outputs], root) != other_outputs
    ):
        raise ValueError("The accepted native output bytes differ from their receipt")
    install = work / "install"
    install.mkdir()
    shutil.copytree(source_framework, install / framework.name, symlinks=True)
    third_party = root / "ThirdParty"
    if third_party.exists() or third_party.is_symlink():
        shutil.copytree(third_party, install / third_party.name, symlinks=True)
    if (root / "LICENSE").is_file():
        shutil.copy2(root / "LICENSE", install / "LICENSE", follow_symlinks=False)
    if escaping_symlink(install) is not None:
        raise ValueError("An installed C payload symlink escapes its copied tree")
    installed = hashes(files(install), install)
    if {
        name: digest
        for name, digest in installed.items()
        if Path(name).is_relative_to(framework.name)
    } != framework_outputs:
        raise ValueError(
            "The copied framework differs from the accepted output inventory in its receipt"
        )
    info = plistlib.loads((install / framework.name / "Resources/Info.plist").read_bytes())
    if info.get("MinimumOSVersion") != minimum_macos:
        raise ValueError(
            "The copied framework and its receipt declare different minimum macOS versions"
        )
    return install, installed, minimum_macos


def _stage_generated_c(root, work, framework, receipt, inspector, receipt_session=None):
    for name, product in xcframeworks(root).items():
        bundle = product.artifact / "macos-arm64_x86_64" / (product.module + ".framework")
        if receipt != product.receipt or root / framework != bundle:
            continue
        with build_lock(root / ".native-build"):
            if receipt.resolve(strict=True) != receipt or not receipt.is_file():
                raise ValueError("Expected an ordinary generated C receipt")
            if bundle.resolve(strict=True) != bundle:
                raise ValueError("The selected C framework must stay inside its declared SDK path")
            prepare_generated(root, product=name, verify=True)
            raw = receipt.read_bytes()
            record = json.loads(raw.decode("utf-8"))
            product._verify_receipt(
                record,
                inspect_native=True,
                inspector=inspector,
                receipt_session=receipt_session,
            )
            # Native inspection runs an ABI probe. Recheck producer inputs afterward.
            if (
                record["inputs"],
                record.get("buildScriptInputDirectories"),
            ) != product._input_snapshot(receipt=record):
                raise ValueError("The accepted native input bytes differ from their receipt")
            staged = _stage_c(root, work, framework, record)
            if (
                receipt.resolve(strict=True) != receipt
                or not receipt.is_file()
                or receipt.read_bytes() != raw
            ):
                raise ValueError("The C receipt changed while staging the installed framework")
            return (*staged, record["toolInputs"][MACHO_INSPECTOR.as_posix()])
    raise ValueError("The C receipt must match a generated SDK product")


def _run_c(
    root,
    work,
    framework,
    header,
    c_arguments,
    runner=None,
    *,
    c_fixture=_C_FIXTURE,
    c_receipt=_C_RECEIPT,
    c_tools=None,
):
    receipt = _c_file(root, c_receipt, ".json", directory="Artifacts")
    if receipt != root / _relative(c_receipt):
        raise ValueError("The C receipt must match a generated SDK product")
    fixture = _c_file(root, c_fixture, ".c")
    fixture_paths = {Path(c_fixture).as_posix(), fixture.relative_to(root).as_posix()}
    tracked = _git(root, "--literal-pathspecs", "ls-files", "-z", "--", *sorted(fixture_paths))
    if not fixture_paths <= set(tracked.split("\0")):
        raise ValueError("The C fixture must be tracked in the SDK")
    run = runner or _run
    client = work / "client"
    owned = work / "files"
    binary = client / "consumer"
    dependencies = client / "headers.d"
    command = []

    def compile_and_record(argv, *, cwd, env, check):
        command.extend(argv)
        return run(argv, cwd=cwd, env=env)

    scope = installed_c_tools(root) if c_tools is None else nullcontext(c_tools)
    with scope as (tools_root, inspector, receipt_session):
        if tools_root != root:
            raise ValueError("Installed C tools belong to another SDK checkout")
        install, installed, minimum_macos, inspector_sha256 = _stage_generated_c(
            root, work, framework, receipt, inspector, receipt_session
        )
        env = _environment(work)
        client.mkdir()
        shutil.copy2(fixture, client / "main.c")
        owned.mkdir()
        compile_c(
            "main.c",
            output=binary,
            compiler=("/usr/bin/xcrun", "clang"),
            cwd=client,
            env=env,
            flags=(
                "-MD",
                "-MT",
                _C_DEPENDENCY_TARGET,
                "-MF",
                dependencies,
                "-mmacosx-version-min=" + minimum_macos,
            ),
            libraries=("-F", install, "-framework", framework.stem, "-Wl,-rpath," + str(install)),
            runner=compile_and_record,
        )
        dependency_text = dependencies.read_text(encoding="utf-8")
        paths = {
            (client / path).resolve()
            for path in inspector.clang_dependency_sources(
                dependency_text, _C_DEPENDENCY_TARGET, expected_sha256=inspector_sha256
            )
        }
    resolved = (install / framework.name / "Headers" / header).resolve(strict=True)
    if resolved not in paths or any(path.is_relative_to(root) for path in paths):
        raise ValueError(
            "The C compiler must consume only the installed SDK header, not SDK sources"
        )
    arguments = c_arguments(client, owned) if c_arguments is not None else (owned,)
    runtime = run([str(binary), *map(str, arguments)], cwd=client, env=env)
    if hashes(files(install), install) != installed:
        raise ValueError("The installed C payload changed during compilation or execution")
    return {
        "compileCommand": command,
        "headerDependencies": dependency_text,
        "resolvedFrameworkHeader": str(resolved),
        "installedFiles": installed,
        "runtimeOutput": runtime.stdout,
    }
