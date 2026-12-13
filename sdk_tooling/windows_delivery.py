"""Build and accept native Windows x64 artifacts."""

import os
import platform
import re
import shutil
import subprocess
from pathlib import Path

from . import artifacts, c_compiler, c_headers, vm_environment, windows
from .adapters import support_inputs
from .ffi import NOTICE_TARGETS
from .git_context import checkout_status
from .native_plan import ffi_product, sdk_relative_path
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


def export_native(built, inventory, artifact_root):
    """Export an exact accepted x64 build and receipt under the caller's build lock."""
    built = Path(built).resolve(strict=True)
    root = Path(artifact_root).resolve()
    destination = root / "sdk-windows" / RID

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


def accept_x64(
    root,
    *,
    c_fixture,
    receipt_name=None,
    sdk_fixture=None,
    workspace_checks=True,
    build_only=False,
    require_fingerprint=True,
    c_standard="c17",
    c_flags=(),
):
    """Build one SDK and run its Windows x64 acceptance on a native Windows host.

    The C caller loads a separately staged DLL. The optional SDK fixture receives
    the disposable candidate directory and a command runner using the same tools.
    It returns a dict of extra receipt fields. Build-only mode ends before tests.
    Return the host architecture.
    """
    root = Path(root).resolve(strict=True)
    host = windows.host_architecture()
    env, tools = windows.native_msvc_environment(host, target_architecture="x64")
    env["RUSTUP_AUTO_INSTALL"] = "0"

    def run(*command, cwd=root, timeout=None):
        subprocess.run(command, cwd=cwd, env=env, check=True, timeout=timeout)

    def source_identity():
        return acceptance_source(
            root, match_actions=True, environment=env, require_fingerprint=require_fingerprint
        )

    if not build_only:
        source, fingerprint = source_identity()
        if receipt_name is not None:
            name = artifacts.canonical_relative(receipt_name)
            if name is None or len(name.parts) != 1 or name.suffix != ".json":
                raise ValueError("Windows acceptance receipt must be a JSON filename")

        def fixture_path():
            return root / sdk_relative_path(root, c_fixture, "C ABI fixture")

        fixture_digest = artifacts.file_sha256(fixture_path())

    support = support_inputs(root)
    run(*locked_fetch_args())
    c_headers.prepare_generated(root, env=env)
    native = ffi_product(root)
    built = windows.build_library(native, env, tools, "x64", native_host=host)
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
        verified, native_receipt = windows.verify_artifact(native, "x64", environment=env)
        toolchain = {"backend": "msvc", "host": windows.MSVC_TARGETS[host], "target": TARGET}
        if verified != built or native_receipt.get("toolchain") != toolchain:
            raise ValueError("Windows x64 library differs from the selected host build")

        dll, import_library = stage_verified_library(native, built, candidate, native_receipt)
        outputs = native_receipt["outputs"]
        staged = {path.name: outputs[path.name] for path in (dll, import_library)}
        native_receipt_digest = artifacts.file_sha256(built / "native-build.json")
        inventory = outputs | {"native-build.json": native_receipt_digest}

        def verify_inputs():
            if (
                source_identity() != (source, fingerprint)
                or support_inputs(root) != support
                or artifacts.file_sha256(fixture_path()) != fixture_digest
            ):
                raise ValueError("SDK inputs changed during Windows acceptance")
            if artifacts.hashes((dll, import_library), candidate) != staged:
                raise ValueError("Staged Windows files changed during acceptance")
            if artifacts.hashes(artifacts.files(built), built) != inventory:
                raise ValueError("The Windows native build changed during acceptance")

        verify_inputs()
        windows.require_pe_machine(dll, "x64")
        executable = candidate / "abi.exe"
        c_compiler.compile_c(
            fixture_path(),
            output=executable,
            compiler=[tools / "cl.exe"],
            include_dirs=[native.ffi / "include"],
            libraries=[import_library],
            standard=c_standard,
            flags=c_flags,
            style="msvc",
            cwd=candidate,
            env=env,
        )
        windows.require_pe_machine(executable, "x64")
        run(executable, cwd=candidate)
        extras = {}
        if sdk_fixture is not None:
            verify_inputs()
            extras = sdk_fixture(candidate, run)
        verify_inputs()
        if windows.verify_artifact(native, "x64", environment=env) != (built, native_receipt):
            raise ValueError("The Windows native build changed during acceptance")

        if receipt_name is not None:
            receipt = {
                "source": source,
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
                export_native(built, inventory, evidence_dir)
            artifacts.write_json(evidence_dir / receipt_name, receipt | extras)
    return host
