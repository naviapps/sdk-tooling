"""Build and run a C client against a copied framework and its retained receipt."""

import json
import plistlib
import re
import shutil
from pathlib import Path

from ..artifacts import build_lock, files, hashes
from ..c_compiler import compile_c
from ..c_headers import bundled_macos_declarations, prepare_generated
from ..manifest import NATIVE_SECTION_INPUT, native_section_sha256, read_section
from ..xcframework import xcframeworks
from .workspace import _environment, _git, _run, escaping_symlink

_C_FIXTURE = "fixtures/consumers/c/main.c"
_C_RECEIPT = "Artifacts/native-build.json"
_C_DEPENDENCY_TARGET = "sdk-consumer"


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


def _matches_receipt_inputs(root, expected, framework, outputs):
    sources = {name: root / _relative(name) for name in expected if name != NATIVE_SECTION_INPUT}
    missing = {
        name
        for name, path in sources.items()
        if (path.suffix == ".h" or path.name == "module.modulemap")
        and not (path.exists() or path.is_symlink())
    }
    observed = hashes([path for name, path in sources.items() if name not in missing], root)
    if NATIVE_SECTION_INPUT in expected:
        observed[NATIVE_SECTION_INPUT] = native_section_sha256(root)
    if observed != {name: digest for name, digest in expected.items() if name not in missing}:
        return False
    if missing:
        for generated, retained in bundled_macos_declarations(root, root / framework).items():
            name = generated.relative_to(root).as_posix()
            digest = outputs.get(retained.relative_to(root).as_posix())
            if name in missing and digest is not None and digest == expected[name]:
                observed[name] = digest
                missing.remove(name)
    if missing:
        # Some declarations, such as Windows-only headers, have no bundled copy.
        prepare_generated(root, verify=True)
        observed.update(hashes(sources.values(), root))
    return observed == expected


def _stage_c(root, work, framework, receipt_path):
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    configuration = receipt.get("configuration")
    minimum_macos = configuration.get("minimumMacOS") if isinstance(configuration, dict) else None
    if not isinstance(minimum_macos, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", minimum_macos):
        raise ValueError("The native receipt must declare a minimum macOS version")
    source_framework = root / framework
    if source_framework.resolve(strict=True) != root.resolve() / framework:
        raise ValueError("The selected C framework must stay inside its declared SDK path")
    inputs, outputs = receipt["inputs"], receipt["outputs"]
    framework_outputs, other_outputs = {}, {}
    for name, digest in outputs.items():
        path = _relative(name)
        if path.as_posix() != name:
            raise ValueError("The native receipt must use canonical output paths")
        if path.is_relative_to(framework):
            installed_name = Path(framework.name) / path.relative_to(framework)
            framework_outputs[installed_name.as_posix()] = digest
        else:
            other_outputs[name] = digest
    if (
        not inputs
        or not framework_outputs
        or hashes([root / name for name in other_outputs], root) != other_outputs
        or not _matches_receipt_inputs(root, inputs, framework, outputs)
    ):
        raise ValueError("The accepted native input/output bytes differ from their receipt")
    install = work / "install"
    install.mkdir()
    shutil.copytree(source_framework, install / framework.name, symlinks=True)
    shutil.copytree(root / "ThirdParty", install / "ThirdParty", symlinks=True)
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


def _clang_dependencies(text, client):
    # Clang writes a single Make rule. Quotes are literal in dependency names,
    # while whitespace, hashes and dollar signs have Make-specific spellings.
    rule = text.replace("\\\n", " ").rstrip("\n")
    target, separator, dependencies = rule.partition(":")
    if target != _C_DEPENDENCY_TARGET or not separator or "\n" in dependencies:
        raise ValueError("Expected one Clang dependency rule for the C consumer")
    words = re.findall(r"(?:\\[ \t#\\]|[^ \t])+", dependencies)
    return [
        (client / re.sub(r"\\([ \t#\\])", r"\1", word).replace("$$", "$")).resolve()
        for word in words
    ]


def _stage_generated_c(root, work, framework, receipt):
    if read_section(root, "native", required=False) is not None:
        for name, product in xcframeworks(root).items():
            bundle = product.artifact / "macos-arm64_x86_64" / (product.module + ".framework")
            if receipt == product.receipt and root / framework == bundle:
                with build_lock(root / ".native-build"):
                    prepare_generated(root, product=name, verify=True)
                    product.verify()
                    return _stage_c(root, work, framework, receipt)
    raise ValueError("The C receipt must be tracked or match a generated SDK product")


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
):
    receipt = _c_file(root, c_receipt, ".json", directory="Artifacts")
    fixture = _c_file(root, c_fixture, ".c")
    fixture_paths = {Path(c_fixture).as_posix(), fixture.relative_to(root).as_posix()}
    receipt_paths = {Path(c_receipt).as_posix(), receipt.relative_to(root).as_posix()}
    paths = sorted(fixture_paths | receipt_paths)
    tracked = set(_git(root, "--literal-pathspecs", "ls-files", "-z", "--", *paths).split("\0"))
    if not fixture_paths <= tracked:
        raise ValueError("The C fixture must be tracked in the SDK")
    if receipt_paths <= tracked:
        install, installed, minimum_macos = _stage_c(root, work, framework, receipt)
    elif len(receipt_paths) == 1:
        install, installed, minimum_macos = _stage_generated_c(root, work, framework, receipt)
    else:
        raise ValueError("The C receipt and its alias must be tracked in the SDK")
    run = runner or _run
    env = _environment(work)
    client = work / "client"
    client.mkdir()
    shutil.copy2(fixture, client / "main.c")
    owned = work / "files"
    owned.mkdir()
    binary = client / "consumer"
    dependencies = client / "headers.d"
    command = []

    def compile_and_record(argv, *, cwd, env, check):
        command.extend(argv)
        return run(argv, cwd=cwd, env=env)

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
    paths = _clang_dependencies(dependency_text, client)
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
