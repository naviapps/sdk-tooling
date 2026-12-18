"""Build and accept native Windows x64 artifacts."""

import json
import platform
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from . import artifacts, c_compiler, c_headers, rust_tools, vm_environment, windows
from .cargo import _notice_environment
from .distribution import ordinary_file
from .ffi import CARGO_BUILD_RECEIPT, NOTICE_TARGETS
from .manifest import read_section
from .native_plan import ffi_product, sdk_relative_path
from .windows_acceptance import RID as RID
from .windows_acceptance import TARGET as TARGET
from .windows_acceptance import TOOLING_ROOT, stage_registry, x64_environment
from .windows_acceptance import acceptance_source as acceptance_source
from .workspaces import temporary_workspace


@dataclass(frozen=True, kw_only=True)
class X64Acceptance:
    """Select one product's files, fixtures and policy for Windows acceptance."""

    product: str | None = None
    c_fixture: str
    additional_c_fixtures: tuple[str, ...] = ()
    c_arguments: Callable | None = None
    receipt_name: str | None = None
    sdk_fixture: Callable | None = None
    c_standard: str = "c17"
    c_flags: tuple[str, ...] = ()
    source_inputs: Callable[[], dict[str, str]] | None = None
    allow_import: Callable[[str], bool] | None = None
    stage_extra: Callable | None = None
    minimum_windows_build: int | None = None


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


def _ordinary_path(path):
    return not (path.is_symlink() or path.is_junction())


def _export_native(built, inventory, artifact_root, *, capture_inventory, product=None):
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
        if capture_inventory(stage) != inventory:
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
    """Run x64 C callers, rechecking inputs between them."""
    candidate = dll.parent
    import_library = dll.with_suffix(".dll.lib")
    separate_work = len(fixtures) > 1 or arguments is not None
    for index, fixture in enumerate(fixtures, start=1):
        if index > 1:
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


def _require_minimum_windows_build(build):
    if type(build) is not int or build <= 0:
        raise ValueError("minimum_windows_build must be a positive integer")
    if sys.platform != "win32" or sys.getwindowsversion().build < build:
        raise ValueError(f"Windows build {build} or later is required for SDK acceptance")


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
        _require_minimum_windows_build(settings["minimum_windows_build"])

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
    acceptance = X64Acceptance(
        product=product,
        c_fixture=c_fixture,
        additional_c_fixtures=additional_c_fixtures,
        c_arguments=c_arguments,
        receipt_name=receipt_name,
        sdk_fixture=sdk_fixture,
        c_standard=c_standard,
        c_flags=c_flags,
        source_inputs=source_inputs,
        stage_extra=stage_extra,
    )
    with ExitStack() as resources:
        session = _AcceptanceSession(
            root,
            environment,
            require_fingerprint,
            configure_environment,
            resources=resources,
            build_only=build_only,
        )
        fixture_inputs = None if build_only else _fixture_inputs(session.root, acceptance)
        session.prepare(validate_dependencies)
        _accept_product(
            session,
            acceptance,
            ffi_product(session.root, product),
            fixture_inputs,
            workspace_checks=workspace_checks,
            build_only=build_only,
            inspect=inspect,
        )
        return session.host


@contextmanager
def _support_inventory(root, environment):
    env = _notice_environment(windows._native_tool_environment(environment), offline=False)
    with temporary_workspace(None, prefix="sdk-support-") as workspace:
        rust_root, checked_executable = stage_registry(root, env, workspace.resolve())

        def capture():
            return json.loads(
                subprocess.check_output(
                    [checked_executable(), "support-inputs", root, TOOLING_ROOT, rust_root],
                    cwd=root,
                    env=env,
                )
            )

        yield capture


class _AcceptanceSession:
    def __init__(
        self,
        root,
        environment,
        require_fingerprint,
        configure_environment=None,
        *,
        resources,
        build_only=False,
    ):
        self.root = Path(root).resolve(strict=True)
        self.host, self.env, self.tools = x64_environment(
            environment, configure=configure_environment
        )
        self._require_fingerprint = require_fingerprint
        self.source = None if build_only else self.source_identity()
        self.capture_support = resources.enter_context(_support_inventory(self.root, self.env))
        self.support = self.capture_support()

    def run(self, *command, cwd=None, timeout=None):
        subprocess.run(command, cwd=cwd or self.root, env=self.env, check=True, timeout=timeout)

    def source_identity(self):
        return acceptance_source(
            self.root,
            match_actions=True,
            environment=self.env,
            require_fingerprint=self._require_fingerprint,
        )

    def prepare(self, validate_dependencies=None):
        self.run(*locked_fetch_args())
        if validate_dependencies is not None:
            validate_dependencies(self.env)
        c_headers.prepare_generated(self.root, env=self.env)


def _fixture_inputs(root, acceptance):
    if acceptance.receipt_name is not None:
        name = artifacts.canonical_relative(acceptance.receipt_name)
        if name is None or len(name.parts) != 1 or name.suffix != ".json":
            raise ValueError("Windows acceptance receipt must be a JSON filename")
    names = (acceptance.c_fixture, *acceptance.additional_c_fixtures)
    sources = (
        ordinary_file(root, sdk_relative_path(root, name, "C ABI fixture")) for name in names
    )
    inputs = {source: artifacts.file_sha256(source) for source in sources}
    if len(inputs) != len(names):
        raise ValueError("Windows acceptance requires distinct C fixtures")
    return inputs


def accept_x64_batch(root, acceptances, *, environment=None):
    """Prepare one checkout and accept each declared product on the same Windows host.

    Each product runs its own C and SDK fixtures and publishes independent evidence.
    Keep temporary helpers alive for the batch and release them on success or error.
    Return the native host architecture after every product passes.
    """
    acceptances = tuple(acceptances)
    products = [acceptance.product for acceptance in acceptances]
    receipts = [
        acceptance.receipt_name.casefold()
        for acceptance in acceptances
        if acceptance.receipt_name is not None
    ]
    if (
        not products
        or any(not product or not re.fullmatch(r"[a-z][a-z0-9-]*", product) for product in products)
        or len(set(products)) != len(products)
        or len(set(receipts)) != len(receipts)
    ):
        raise ValueError("Select distinct Windows products and acceptance receipts")
    for acceptance in acceptances:
        if acceptance.minimum_windows_build is not None:
            _require_minimum_windows_build(acceptance.minimum_windows_build)

    with ExitStack() as resources:
        session = _AcceptanceSession(
            root, environment, require_fingerprint=True, resources=resources
        )
        root, env = session.root, session.env
        natives = [ffi_product(root, product) for product in products]
        fixture_inputs = [_fixture_inputs(root, acceptance) for acceptance in acceptances]
        session.prepare()

        def product_inputs():
            return [
                (
                    dict((acceptance.source_inputs or native.build_sources)()),
                    _header_inputs(native),
                )
                for native, acceptance in zip(natives, acceptances, strict=True)
            ]

        prepared_inputs = product_inputs()

        def verify_product_inputs():
            if product_inputs() != prepared_inputs or any(
                _fixture_inputs(root, acceptance) != inputs
                for acceptance, inputs in zip(acceptances, fixture_inputs, strict=True)
            ):
                raise ValueError("SDK product inputs changed during Windows acceptance")

        rust_tools.select_build_rustc(root, env, compiler="rustc")
        tooling = windows.tool_inputs()
        scan = resources.enter_context(
            windows.pe_inspector(
                cwd=root,
                env=env,
                target=TARGET,
                digest=tooling[windows.PE_INSPECTOR.as_posix()],
                header_digest=tooling[rust_tools.C_HEADER_SOURCE.as_posix()],
                pe_header_digest=tooling[rust_tools.PE_HEADER_SOURCE.as_posix()],
            )
        )
        receipt_tool = resources.enter_context(
            windows._cargo_receipt(
                root,
                env,
                tooling[CARGO_BUILD_RECEIPT.as_posix()],
                target=windows.MSVC_TARGETS[session.host],
            )
        )
        helpers = {"receipt_tool": receipt_tool, "expected_tool_inputs": tooling}

        def inspect(native, acceptance, path):
            return scan.inspect_c_header(
                path,
                windows.MSVC_MACHINES["x64"],
                native.abi_headers(windows=True),
                native.symbol_prefix,
                allow_import=acceptance.allow_import,
                require_static_crt=True,
            )

        for index, (acceptance, native, inputs) in enumerate(
            zip(acceptances, natives, fixture_inputs, strict=True)
        ):
            _accept_product(
                session,
                acceptance,
                native,
                inputs,
                workspace_checks=index == 0,
                inspect=partial(inspect, native, acceptance),
                verify_product_inputs=verify_product_inputs,
                helper_options=helpers,
            )
        return session.host


def _header_inputs(native):
    root = native.root
    return {
        header.relative_to(root).as_posix(): artifacts.file_sha256(
            ordinary_file(root, header.relative_to(root))
        )
        for header in native.abi_headers(windows=True)
    }


def _accept_product(
    session,
    acceptance,
    native,
    fixture_inputs,
    *,
    workspace_checks,
    build_only=False,
    inspect=None,
    verify_product_inputs=None,
    helper_options=None,
):
    root, host, env, tools = session.root, session.host, session.env, session.tools
    support = session.support
    product = acceptance.product
    output_root = root / ".native-build/windows" / product if product is not None else None
    with windows._built_artifact(
        native,
        env,
        tools,
        "x64",
        native_host=host,
        output_root=output_root,
        source_inputs=acceptance.source_inputs,
        inspect=inspect,
        stage_extra=acceptance.stage_extra,
        **(helper_options or {}),
    ) as build:
        if build_only:
            if session.capture_support() != support:
                raise ValueError("SDK inputs changed during the Windows build")
            return

        if workspace_checks:
            workspace = ("--workspace", "--target", TARGET, "--locked", "--offline")
            session.run("cargo", "clippy", *workspace, "--all-targets", "--", "-D", "warnings")
            session.run("cargo", "test", *workspace)

        built, native_receipt = build.path, build.receipt
        capture_inventory = partial(windows.output_inventory, root, env=build.registry_env)

        def verify_dependencies():
            return native.dependency_provenance(
                env, targets=[TARGET], notice_env=build.registry_env
            )

        def verify_build(**options):
            destination, _ = windows._output(native, "x64", output_root)
            if destination != built:
                raise ValueError("The Windows native build changed during acceptance")
            # Only this publication's receipt can authorize reuse of its PE inspection.
            windows._verify_receipt(
                native,
                destination,
                "x64",
                native_receipt,
                source_inputs=acceptance.source_inputs,
                dependency_proof=verify_dependencies,
                environment=build.registry_env,
                receipt_tool=build.receipt_tool,
                expected_receipt_sha256=build.receipt_sha256,
                verified_contract=build.contract,
                **options,
            )

        output_dir = root / ".native-build"
        with (
            artifacts.build_lock(output_dir),
            temporary_workspace(output_dir, prefix="windows-x64-") as candidate,
        ):
            dll = candidate / (native.library + ".dll")
            import_library = dll.with_suffix(".dll.lib")
            toolchain = {"backend": "msvc", "host": windows.MSVC_TARGETS[host], "target": TARGET}
            if native_receipt.get("toolchain") != toolchain:
                raise ValueError("Windows x64 library differs from the selected host build")

            include_dir = candidate / "include"
            outputs = native_receipt["outputs"]
            staged = {path.name: outputs[path.name] for path in (dll, import_library)}
            staged.update(_stage_c_headers(native, built, candidate, native_receipt["inputs"]))
            inventory = outputs | {"native-build.json": build.receipt_sha256}

            def verify_source():
                if (
                    session.source_identity() != session.source
                    or session.capture_support() != support
                    or _fixture_inputs(root, acceptance) != fixture_inputs
                ):
                    raise ValueError("SDK inputs changed during Windows acceptance")

            def verify_staging():
                if (
                    not _ordinary_path(include_dir)
                    or artifacts.hashes(
                        (dll, import_library, *artifacts.files(include_dir)), candidate
                    )
                    != staged
                ):
                    raise ValueError("Staged Windows files changed during acceptance")

            def verify_inputs():
                verify_source()
                verify_staging()
                if capture_inventory(built) != inventory:
                    raise ValueError("The Windows native build changed during acceptance")

            verify_build(stage_images=(dll, import_library), before_staging=verify_source)
            verify_staging()
            _run_c_fixtures(
                dll,
                fixture_inputs,
                include_dir=include_dir,
                tools=tools,
                env=env,
                verify_inputs=verify_inputs,
                standard=acceptance.c_standard,
                flags=acceptance.c_flags,
                arguments=acceptance.c_arguments,
            )
            extras = {}
            if acceptance.sdk_fixture is not None:
                verify_inputs()
                extras = acceptance.sdk_fixture(candidate, session.run)
            verify_source()
            verify_staging()
            verify_build()
            if verify_product_inputs is not None:
                verify_product_inputs()

            if acceptance.receipt_name is not None:
                source_commit, fingerprint = session.source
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
                    "nativeBuildSha256": build.receipt_sha256,
                    "dllSha256": staged[dll.name],
                }
                if not isinstance(extras, dict) or receipt.keys() & extras.keys():
                    raise ValueError("SDK fixture must supply only distinct extra receipt fields")
                evidence_dir = vm_environment.artifacts_dir(env) or output_dir
                evidence_dir.mkdir(parents=True, exist_ok=True)
                if evidence_dir.resolve() != output_dir.resolve():
                    _export_native(
                        built,
                        inventory,
                        evidence_dir,
                        product=product,
                        capture_inventory=capture_inventory,
                    )
                artifacts.write_json(evidence_dir / acceptance.receipt_name, receipt | extras)
