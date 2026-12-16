"""Build and accept native Windows x64 artifacts."""

import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import artifacts, c_compiler, c_headers, vm_environment, windows
from .adapters import support_inputs
from .distribution import ordinary_file
from .ffi import NOTICE_TARGETS
from .git_context import checkout_status
from .manifest import read_section
from .native_plan import ffi_product, sdk_relative_path
from .registry_sources import RegistryArchiveIndex
from .workspaces import temporary_workspace

TARGET = windows.MSVC_TARGETS["x64"]
RID = "win-x64"


def locked_fetch_args(*, notice_targets=NOTICE_TARGETS):
    """Fetch the x64 build and notice graphs before offline inspection."""
    targets = dict.fromkeys((TARGET, *notice_targets))
    flags = (argument for target in targets for argument in ("--target", target))
    return ("cargo", "fetch", "--locked", *flags)


def stage_verified_library(native, built, candidate, receipt, tooling=artifacts):
    """Copy a verified x64 DLL and its import library for an independent consumer."""
    dll = native.library + ".dll"
    expected = {name: receipt["outputs"][name] for name in (dll, dll + ".lib")}
    if any(not isinstance(digest, str) for digest in expected.values()):
        raise ValueError("Staged DLL or import library differs from its verified receipt")
    return tuple(
        tooling.stage_native(built / name, candidate / name, expected_sha256=digest)
        for name, digest in expected.items()
    )


def acceptance_source(root, *, match_actions=False, environment=None, require_fingerprint=True):
    """Identify the exact clean checkout or captured Windows source snapshot."""
    env = os.environ if environment is None else environment
    captured = vm_environment.source_identity(env, require_fingerprint=require_fingerprint)
    if captured is None:
        commit, dirty = checkout_status(root, env=env)
        if dirty:
            raise ValueError("Windows x64 acceptance requires a clean committed checkout")
        fingerprint = None
    else:
        commit, fingerprint = captured
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", commit or ""):
        raise ValueError("Windows x64 acceptance requires the full source commit SHA")
    if match_actions and env.get("GITHUB_SHA", commit) != commit:
        raise ValueError("Windows x64 acceptance source differs from the Actions revision")
    return commit, fingerprint


def _ordinary_path(path):
    return not (path.is_symlink() or path.is_junction())


def export_native(built, inventory, artifact_root, *, product=None):
    """Export an exact accepted x64 build and receipt under the caller's build lock."""
    built = Path(built).resolve(strict=True)
    root = Path(artifact_root).resolve()
    parent = root / "sdk-windows"
    if product is not None:
        if not isinstance(product, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", product):
            raise ValueError("Windows native export requires a native product ID")
        parent /= product
    destination = parent / RID

    def require_new_output():
        parent = destination.parent.resolve()
        if (
            not _ordinary_path(destination)
            or destination.exists()
            or not parent.is_relative_to(root)
            or parent.is_relative_to(built)
        ):
            raise ValueError(
                "Windows native export requires a new directory inside the artifact root"
            )

    require_new_output()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with temporary_workspace(destination.parent, prefix="native-export-") as temporary:
        stage = temporary / RID
        shutil.copytree(built, stage, symlinks=True)
        if artifacts.hashes(artifacts.files(stage), stage) != inventory:
            raise ValueError("Exported Windows native files differ from the accepted build")
        require_new_output()
        stage.rename(destination)


def _stage_c_headers(native, built, candidate, inputs):
    include = native.ffi / "include"
    packaged = built / "include"
    has_packaged_headers = packaged.exists() or not _ordinary_path(packaged)
    staged = {}
    for source in native.abi_headers(windows=True):
        relative = source.relative_to(native.root).as_posix()
        digest = inputs.get(relative)
        if not isinstance(digest, str):
            raise ValueError(f"Windows native receipt is missing a C header: {relative}")
        name = Path("include") / source.relative_to(include)
        header = (
            ordinary_file(built, name)
            if has_packaged_headers
            else ordinary_file(native.root, relative)
        )
        artifacts.stage_native(header, candidate / name, expected_sha256=digest)
        staged[name.as_posix()] = digest
    return staged


def _run_c_fixtures(
    dll,
    fixtures,
    *,
    include_dir,
    tools,
    env,
    verify_inputs,
    standard="c17",
    flags=(),
    arguments=None,
):
    """Check inputs before each x64 C caller. The caller checks the final result."""
    candidate = dll.parent
    import_library = dll.with_suffix(".dll.lib")
    separate_work = len(fixtures) > 1 or arguments is not None
    for index, fixture in enumerate(fixtures, start=1):
        verify_inputs()
        work = candidate
        if separate_work:
            work = candidate / f"c-{index}"
            work.mkdir()
        executable = candidate / ("abi.exe" if index == 1 else f"abi-{index}.exe")
        c_compiler.compile_c(
            fixture,
            output=executable,
            compiler=[tools / "cl.exe"],
            include_dirs=[include_dir],
            libraries=[import_library],
            standard=standard,
            flags=flags,
            style="msvc",
            cwd=work,
            env=env,
        )
        windows.require_pe_machine(executable, "x64")
        argv = arguments(fixture, work) if arguments is not None else ()
        subprocess.run((executable, *argv), cwd=work, env=env, check=True)


def accept_manifest(root, *, env):
    """Run independent C callers declared for the SDK's Windows x64 acceptance."""
    checks = read_section(root, "checks")
    settings = checks.get("windows")
    keys = {"c_fixtures", "c_standard", "minimum_windows_build"}
    if not isinstance(settings, dict) or settings.keys() - keys:
        raise ValueError("Declare Windows acceptance under [checks.windows] in sdk-tooling.toml")
    fixtures = settings.get("c_fixtures")
    if fixtures is None:
        bindings = checks.get("bindings")
        fixtures = [bindings.get("abi_fixture")] if isinstance(bindings, dict) else []
    if (
        not isinstance(fixtures, list)
        or not fixtures
        or not all(isinstance(fixture, str) and fixture.strip() for fixture in fixtures)
        or len(set(fixtures)) != len(fixtures)
    ):
        raise ValueError("Declare distinct Windows c_fixtures or reuse checks.bindings.abi_fixture")

    standard = settings.get("c_standard", "c17")
    if standard not in ("c11", "c17"):
        raise ValueError("Select c11 or c17 for Windows acceptance")
    if "minimum_windows_build" in settings:
        build = settings["minimum_windows_build"]
        if type(build) is not int or build <= 0:
            raise ValueError("minimum_windows_build must be a positive integer")
        if sys.platform != "win32" or sys.getwindowsversion().build < build:
            raise ValueError(f"Windows build {build} or later is required for SDK acceptance")

    fixture, *additional = fixtures
    host = accept_x64(
        root,
        c_fixture=fixture,
        additional_c_fixtures=tuple(additional),
        c_standard=standard,
        environment=env,
    )
    print(f"Windows x64 SDK acceptance passed on {host}.")


def accept_x64(
    root,
    *,
    c_fixture,
    additional_c_fixtures=(),
    c_arguments=None,
    configure_environment=None,
    validate_dependencies=None,
    receipt_name=None,
    sdk_fixture=None,
    workspace_checks=True,
    build_only=False,
    require_fingerprint=True,
    c_standard="c17",
    c_flags=(),
    environment=None,
    product=None,
    source_inputs=None,
    inspect=None,
    stage_extra=None,
):
    """Build one SDK and run its Windows x64 acceptance on a native Windows host.

    C callers share the verified staged library and headers. Each C fixture in a
    multi-fixture check has a separate working directory. c_arguments receives the
    source and working directory. configure_environment can set SDK build options.
    validate_dependencies can check locked sources after Cargo fetch.
    The SDK fixture receives the candidate and command runner and returns extra
    receipt fields. The launcher may supply its prepared environment.
    A declared product selects a separate build and export directory. A custom
    inspector and source inventory are shared by the build and verifier, and
    stage_extra defines the SDK's published headers and notice layout.
    Build-only mode ends before tests. Return the host architecture.
    """
    root = Path(root).resolve(strict=True)
    host = windows.host_architecture()
    env, tools = windows.native_msvc_environment(host, environment, target_architecture="x64")
    # Native Windows and its x64 emulation run the accepted target directly.
    env.pop("CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUNNER", None)
    if configure_environment is not None:
        env = configure_environment(env)
    env["RUSTUP_AUTO_INSTALL"] = "0"

    def run(*command, cwd=root, timeout=None):
        subprocess.run(command, cwd=cwd, env=env, check=True, timeout=timeout)

    def source_identity():
        return acceptance_source(
            root, match_actions=True, environment=env, require_fingerprint=require_fingerprint
        )

    if not build_only:
        source_commit, fingerprint = source_identity()
        if receipt_name is not None:
            name = artifacts.canonical_relative(receipt_name)
            if name is None or len(name.parts) != 1 or name.suffix != ".json":
                raise ValueError("Windows acceptance receipt must be a JSON filename")

        fixture_names = (c_fixture, *additional_c_fixtures)

        def c_inputs():
            sources = (
                ordinary_file(root, sdk_relative_path(root, name, "C ABI fixture"))
                for name in fixture_names
            )
            return {source: artifacts.file_sha256(source) for source in sources}

        fixture_inputs = c_inputs()
        if len(fixture_inputs) != len(fixture_names):
            raise ValueError("Windows acceptance requires distinct C fixtures")

    support = support_inputs(root)
    run(*locked_fetch_args())
    if validate_dependencies is not None:
        validate_dependencies(env)
    c_headers.prepare_generated(root, env=env)
    native = ffi_product(root, product)
    artifact_options = {
        "output_root": root / ".native-build/windows" / product if product is not None else None,
        "source_inputs": source_inputs,
        "archive_index": RegistryArchiveIndex(),
    }
    with windows._built_artifact(
        native,
        env,
        tools,
        "x64",
        native_host=host,
        inspect=inspect,
        stage_extra=stage_extra,
        **artifact_options,
    ) as (built, receipt_tool, verified_contract):
        if build_only:
            if support_inputs(root) != support:
                raise ValueError("SDK inputs changed during the Windows build")
            return host

        if workspace_checks:
            workspace = ("--workspace", "--target", TARGET, "--locked", "--offline")
            run("cargo", "clippy", *workspace, "--all-targets", "--", "-D", "warnings")
            run("cargo", "test", *workspace)

        output_dir = root / ".native-build"
        with (
            artifacts.build_lock(output_dir),
            temporary_workspace(output_dir, prefix="windows-x64-") as candidate,
        ):
            verified, native_receipt, native_receipt_digest = windows._verify_artifact(
                native,
                "x64",
                environment=env,
                receipt_tool=receipt_tool,
                verified_contract=verified_contract,
                **artifact_options,
            )
            toolchain = {"backend": "msvc", "host": windows.MSVC_TARGETS[host], "target": TARGET}
            if verified != built or native_receipt.get("toolchain") != toolchain:
                raise ValueError("Windows x64 library differs from the selected host build")

            dll, import_library = stage_verified_library(native, built, candidate, native_receipt)
            include_dir = candidate / "include"
            outputs = native_receipt["outputs"]
            staged = {path.name: outputs[path.name] for path in (dll, import_library)}
            staged.update(_stage_c_headers(native, built, candidate, native_receipt["inputs"]))
            inventory = outputs | {"native-build.json": native_receipt_digest}

            def verify_source_and_staging():
                if (
                    source_identity() != (source_commit, fingerprint)
                    or support_inputs(root) != support
                    or c_inputs() != fixture_inputs
                ):
                    raise ValueError("SDK inputs changed during Windows acceptance")
                if (
                    not _ordinary_path(include_dir)
                    or artifacts.hashes(
                        (dll, import_library, *artifacts.files(include_dir)), candidate
                    )
                    != staged
                ):
                    raise ValueError("Staged Windows files changed during acceptance")

            def verify_inputs():
                verify_source_and_staging()
                if artifacts.hashes(artifacts.files(built), built) != inventory:
                    raise ValueError("The Windows native build changed during acceptance")

            _run_c_fixtures(
                dll,
                fixture_inputs,
                include_dir=include_dir,
                tools=tools,
                env=env,
                verify_inputs=verify_inputs,
                standard=c_standard,
                flags=c_flags,
                arguments=c_arguments,
            )
            extras = {}
            if sdk_fixture is not None:
                verify_inputs()
                extras = sdk_fixture(candidate, run)
            verify_source_and_staging()
            # Bind the final inventory to the raw receipt verified before the fixtures.
            final_build, _, _ = windows._verify_artifact(
                native,
                "x64",
                environment=env,
                receipt_tool=receipt_tool,
                expected_receipt_sha256=native_receipt_digest,
                verified_contract=verified_contract,
                **artifact_options,
            )
            if final_build != built:
                raise ValueError("The Windows native build changed during acceptance")

            if receipt_name is not None:
                receipt = {
                    "source": source_commit,
                    "workspaceFingerprint": fingerprint,
                    "target": TARGET,
                    "runtime": RID,
                    "hostArchitecture": host,
                    "supportInputs": support,
                    "os": platform.platform(),
                    "exports": native_receipt["exports"],
                    "run": env.get("GITHUB_RUN_ID"),
                    "attempt": env.get("GITHUB_RUN_ATTEMPT"),
                    "nativeBuildSha256": native_receipt_digest,
                    "dllSha256": staged[dll.name],
                }
                if not isinstance(extras, dict) or receipt.keys() & extras.keys():
                    raise ValueError("SDK fixture must supply only distinct extra receipt fields")
                evidence_dir = vm_environment.artifacts_dir(env) or output_dir
                evidence_dir.mkdir(parents=True, exist_ok=True)
                if evidence_dir.resolve() != output_dir.resolve():
                    export_native(built, inventory, evidence_dir, product=product)
                artifacts.write_json(evidence_dir / receipt_name, receipt | extras)
    return host
