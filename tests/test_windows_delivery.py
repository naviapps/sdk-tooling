import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, DEFAULT, Mock, call, patch, sentinel

from sdk_tooling import artifacts, cargo_tools, windows, windows_delivery
from tests.filesystem_fixtures import symlink_or_skip


class WindowsDeliveryTests(unittest.TestCase):
    def test_support_inventory_runs_the_staged_helper_against_selected_roots(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            binary = root / "sdk-cargo-registry.exe"
            binary.write_bytes(b"compiled support helper")
            tooling_root = Path(windows_delivery.__file__).resolve().parents[1]
            rust_root = root / "site-packages/sdk_tooling/rust-source"
            with (
                patch.object(cargo_tools, "source_root", return_value=rust_root),
                patch.object(cargo_tools, "build_executable", return_value=binary) as build,
                patch.object(windows_delivery.windows, "_native_tool_environment", return_value={}),
                patch.object(
                    windows_delivery.subprocess,
                    "check_output",
                    return_value=b'{"support": "digest"}',
                ) as run,
                windows_delivery._support_inventory(root, {}) as capture,
            ):
                self.assertEqual(capture(), {"support": "digest"})
                executable = run.call_args.args[0][0]
                self.assertNotEqual(executable, binary)
                self.assertEqual(executable.read_bytes(), binary.read_bytes())
                run.assert_called_once_with(
                    [executable, "support-inputs", root, tooling_root, rust_root],
                    cwd=root,
                    env=build.call_args.kwargs["env"],
                )
                executable.write_bytes(b"replaced helper")
                with self.assertRaisesRegex(ValueError, "helper changed"):
                    capture()
                run.assert_called_once()
            build.assert_called_once()
            self.assertFalse(executable.exists())

    def test_native_staging_keeps_previous_library_if_source_differs_from_receipt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            built, candidate = root / "built", root / "consumer"
            built.mkdir()
            candidate.mkdir()
            library = built / "fixture.dll"
            imports = built / "fixture.dll.lib"
            library.write_bytes(b"accepted library")
            imports.write_bytes(b"accepted import library")
            receipt = {"outputs": artifacts.hashes([library, imports], built)}
            previous = candidate / library.name
            previous.write_bytes(b"previous library")
            library.write_bytes(b"changed after verification")

            with self.assertRaisesRegex(ValueError, "staging changed the accepted artifact bytes"):
                windows_delivery.stage_verified_library(
                    SimpleNamespace(library="fixture"), built, candidate, receipt
                )

            self.assertEqual(previous.read_bytes(), b"previous library")
            self.assertEqual(list(candidate.iterdir()), [previous])

    def test_native_export_publishes_the_original_receipt_and_entire_inventory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            built, output, inventory = native_export_fixture(root)
            destination = output / "sdk-windows" / windows_delivery.RID
            capture = partial(windows.output_inventory, Path.cwd())
            (built / "native-build.json").write_bytes(b"changed receipt")
            with self.assertRaisesRegex(ValueError, "differ from the accepted build"):
                windows_delivery._export_native(built, inventory, output, capture_inventory=capture)
            self.assertEqual(list(destination.parent.iterdir()), [])

            (built / "native-build.json").write_bytes(b'{"schema":2}\r\n')
            windows_delivery._export_native(built, inventory, output, capture_inventory=capture)
            self.assertEqual(artifacts.hashes(artifacts.files(destination), destination), inventory)
            self.assertEqual((destination / "native-build.json").read_bytes(), b'{"schema":2}\r\n')

    def test_rust_inventory_preserves_literal_link_digests(self):
        with tempfile.TemporaryDirectory() as temporary:
            built, _, _ = native_export_fixture(Path(temporary).resolve())
            symlink_or_skip(self, built / "absolute", built / "Other" / "notice.txt")
            symlink_or_skip(self, built / "dangling", "absent")
            symlink_or_skip(self, built / "directory", "Other", target_is_directory=True)

            self.assertEqual(
                windows.output_inventory(Path.cwd(), built),
                artifacts.hashes(artifacts.files(built), built),
            )

    def test_native_export_does_not_replace_an_output_created_during_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            built, output, inventory = native_export_fixture(root)
            destination = output / "sdk-windows" / windows_delivery.RID

            def occupy_during_verification(stage):
                destination.mkdir()
                return windows.output_inventory(Path.cwd(), stage)

            with self.assertRaisesRegex(ValueError, "requires a new directory"):
                windows_delivery._export_native(
                    built, inventory, output, capture_inventory=occupy_during_verification
                )
            self.assertEqual(list(destination.parent.iterdir()), [destination])
            self.assertEqual(list(destination.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "creating symlinks on Windows can require privileges")
    def test_native_export_rejects_parent_escape_and_dangling_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            built, output, inventory = native_export_fixture(root)
            output.mkdir()
            parent = output / "sdk-windows"
            outside = root / "other directory"
            capture = Mock(side_effect=AssertionError("Verified an unsafe export path"))
            parent.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "requires a new directory"):
                windows_delivery._export_native(built, inventory, output, capture_inventory=capture)
            self.assertFalse(outside.exists())
            parent.unlink()
            parent.mkdir()
            destination = parent / windows_delivery.RID
            destination.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "requires a new directory"):
                windows_delivery._export_native(built, inventory, output, capture_inventory=capture)
            self.assertTrue(destination.is_symlink())
            self.assertFalse(outside.exists())

    def test_locked_fetch_covers_build_and_notice_graphs(self):
        targets = (
            "x86_64-pc-windows-msvc",
            "aarch64-apple-darwin",
            "x86_64-apple-darwin",
        )
        args = windows_delivery.locked_fetch_args()
        self.assertEqual(args[:3], ("cargo", "fetch", "--locked"))
        self.assertEqual(args[3::2], ("--target",) * len(targets))
        self.assertEqual(args[4::2], targets)
        self.assertEqual(
            windows_delivery.locked_fetch_args(notice_targets=(windows_delivery.TARGET,)),
            ("cargo", "fetch", "--locked", "--target", windows_delivery.TARGET),
        )

    def test_captured_source_requires_commit_and_fingerprint(self):
        commit, digest = "a" * 40, "b" * 64
        values = {"VM_RUNNER_SOURCE_COMMIT": commit, "VM_RUNNER_SOURCE_FINGERPRINT": digest}
        with patch.dict(os.environ, values, clear=True):
            self.assertEqual(windows_delivery.acceptance_source(Path.cwd()), (commit, digest))
            del os.environ["VM_RUNNER_SOURCE_FINGERPRINT"]
            with self.assertRaisesRegex(ValueError, "workspace SHA-256"):
                windows_delivery.acceptance_source(Path.cwd())

    def test_uncommitted_checkout_cannot_supply_acceptance_source(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(
                subprocess,
                "check_output",
                return_value=b"# branch.oid " + b"a" * 40 + b"\0? raw-name-\xff\0",
            ),
            self.assertRaisesRegex(ValueError, "clean committed checkout"),
        ):
            windows_delivery.acceptance_source(Path.cwd())

    def test_committed_checkout_uses_the_full_git_hash_from_status(self):
        for commit in ("a" * 40, "b" * 64):
            output = f"# branch.oid {commit}\0# branch.head (detached)\0".encode()
            with (
                self.subTest(commit=commit),
                patch.object(subprocess, "check_output", return_value=output) as git,
            ):
                source = windows_delivery.acceptance_source(
                    Path.cwd(), match_actions=True, environment={"GITHUB_SHA": commit}
                )
                self.assertEqual(source, (commit, None))
                git.assert_called_once()


class ManifestAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.manifest = self.root / "sdk-tooling.toml"
        self.accept = self.enterContext(
            patch.object(windows_delivery, "accept_x64", return_value="x64")
        )
        self.env = {"PATH": "selected tool path"}

    def test_uses_existing_bindings_fixture_and_configured_c_standard(self):
        self.manifest.write_text(
            '[checks.bindings]\nabi_fixture = "fixtures/abi.c"\n'
            '[checks.windows]\nc_standard = "c11"\n',
            encoding="utf-8",
        )

        windows_delivery.accept_manifest(self.root, env=self.env)

        self.accept.assert_called_once_with(
            self.root,
            c_fixture="fixtures/abi.c",
            additional_c_fixtures=(),
            c_standard="c11",
            environment=self.env,
        )

    def test_rejects_old_windows_and_runs_both_declared_fixtures_on_the_required_build(self):
        self.manifest.write_text(
            '[checks.windows]\nc_fixtures = ["abi.c", "consumer.c"]\n'
            "minimum_windows_build = 26100\n",
            encoding="utf-8",
        )
        with (
            patch.object(windows_delivery.sys, "platform", "win32"),
            patch.object(windows_delivery.sys, "getwindowsversion", create=True) as version,
        ):
            version.return_value = SimpleNamespace(build=26099)
            with self.assertRaisesRegex(ValueError, "Windows build 26100 or later"):
                windows_delivery.accept_manifest(self.root, env=self.env)
            self.accept.assert_not_called()

            version.return_value = SimpleNamespace(build=26100)
            windows_delivery.accept_manifest(self.root, env=self.env)

        self.accept.assert_called_once_with(
            self.root,
            c_fixture="abi.c",
            additional_c_fixtures=("consumer.c",),
            c_standard="c17",
            environment=self.env,
        )

    def test_does_not_start_acceptance_for_invalid_manifest_settings(self):
        for option in (
            "unknown = true",
            'c_standard = "c99"',
            "minimum_windows_build = true",
            "minimum_windows_build = 0",
            'c_fixtures = ["abi.c", "abi.c"]',
            'c_fixtures = ["abi.c", ""]',
            'c_fixtures = ["abi.c", 3]',
            "c_fixtures = []",
        ):
            with self.subTest(option=option):
                self.manifest.write_text(f"[checks.windows]\n{option}\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    windows_delivery.accept_manifest(self.root, env=self.env)

        self.accept.assert_not_called()


def native_export_fixture(root):
    built = root / "built"
    (built / "Other").mkdir(parents=True)
    (built / "lib.dll").write_bytes(b"native fixture")
    (built / "Other" / "notice.txt").write_bytes(b"license fixture")
    (built / "native-build.json").write_bytes(b'{"schema":2}\r\n')
    return built, root / "accepted outputs", artifacts.hashes(artifacts.files(built), built)


class WindowsAcceptanceTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.source = "a" * 40
        self.fingerprint = "b" * 64
        self.output = self.root / ".native-build"
        self.evidence = self.root / "accepted"
        self.tools = self.root / "msvc"
        self.env = {
            "VM_RUNNER_SOURCE_COMMIT": self.source,
            "VM_RUNNER_SOURCE_FINGERPRINT": self.fingerprint,
            "VM_RUNNER_ARTIFACTS_DIR": str(self.evidence),
            "GITHUB_SHA": self.source,
            "GITHUB_RUN_ID": "42",
            "GITHUB_RUN_ATTEMPT": "3",
        }
        self.registry_env = self.env | {"LIB": "ARM64 host libraries"}
        self.c_fixture = self.root / "abi.c"
        self.c_fixture.write_bytes(b"fixture source")
        self.built = self.output / "windows" / windows_delivery.RID
        self.built.mkdir(parents=True)
        self.dll = self.built / "fixture.dll"
        self.imports = self.built / "fixture.dll.lib"
        self.dll.write_bytes(b"accepted DLL")
        self.imports.write_bytes(b"accepted import lib")
        ffi = self.root / "ffi"
        self.public_header = ffi / "include" / "windows" / "fixture.h"
        self.public_header.parent.mkdir(parents=True)
        self.public_header.write_bytes(b"accepted nested header")
        self.native_contract = windows.PEContract(
            {"exports": ["fixture_abi_version"]}, {"fixture_abi_version": 1}
        )
        self.native_receipt = {
            "schema": 2,
            "target": windows_delivery.TARGET,
            "compiler": "rustc 1.99.1 fixture",
            "toolInputs": {},
            "toolchain": {
                "backend": "msvc",
                "host": "aarch64-pc-windows-msvc",
                "target": windows_delivery.TARGET,
            },
            "exports": ["fixture_abi_version"],
            "inspection": {"exports": ["fixture_abi_version"]},
            "abiProbeArchitecture": "x64",
            "abiVersions": dict(self.native_contract.abi_versions),
            "dependencies": {},
            "outputs": artifacts.hashes((self.dll, self.imports), self.built),
            "inputs": artifacts.hashes([self.public_header], self.root),
        }
        self.native_record = self.built / "native-build.json"
        artifacts.write_json(self.native_record, self.native_receipt)
        self.windows = stack.enter_context(
            patch.multiple(
                windows_delivery.windows,
                native_msvc_environment=DEFAULT,
                host_architecture=DEFAULT,
                _built_artifact=DEFAULT,
                require_pe_machine=DEFAULT,
                tool_inputs=DEFAULT,
                verify_units=DEFAULT,
            )
        )
        self.verify_receipt = stack.enter_context(
            patch.object(windows, "_verify_receipt", wraps=windows._verify_receipt)
        )
        self.windows["tool_inputs"].return_value = {}
        self.windows["native_msvc_environment"].return_value = self.env, self.tools
        self.windows["host_architecture"].return_value = "arm64"
        self.windows["_built_artifact"].side_effect = lambda *args, **kwargs: self.published_build(
            self.built, sentinel.receipt_tool, self.native_contract
        )
        self.native = SimpleNamespace(
            library="fixture",
            compiler="1.99.1",
            package="fixture-ffi",
            ffi=ffi,
            root=self.root,
            abi_headers=lambda *, windows: [self.public_header],
            build_sources=lambda: self.native_receipt["inputs"],
            dependency_provenance=Mock(return_value={}),
        )
        self.product = stack.enter_context(
            patch.object(windows_delivery, "ffi_product", return_value=self.native)
        )
        self.headers = stack.enter_context(
            patch.object(windows_delivery.c_headers, "prepare_generated")
        )
        self.support = Mock(return_value={"SDK": "unchanged"})
        self.support_inventory = stack.enter_context(
            patch.object(
                windows_delivery, "_support_inventory", return_value=nullcontext(self.support)
            )
        )
        self.command = stack.enter_context(patch.object(windows_delivery, "subprocess")).run
        self.compile_c = stack.enter_context(patch.object(windows_delivery.c_compiler, "compile_c"))
        self.inventory = stack.enter_context(
            patch.object(
                windows,
                "output_inventory",
                side_effect=lambda _root, directory, *, env=None: artifacts.hashes(
                    artifacts.files(directory), directory
                ),
            )
        )

    def published_build(self, path, receipt_tool, contract):
        receipt = path / "native-build.json"
        return nullcontext(
            windows._PublishedBuild(
                path,
                json.loads(receipt.read_bytes()),
                artifacts.file_sha256(receipt),
                receipt_tool,
                contract,
                self.registry_env,
            )
        )

    def accept(self, **kwargs):
        return windows_delivery.accept_x64(
            self.root, **({"c_fixture": self.c_fixture.name} | kwargs)
        )

    def test_accepts_workspace_c_and_sdk_fixture_with_exact_evidence(self):
        runner = "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUNNER"
        inherited = self.env | {runner: "inherited"}
        self.windows["native_msvc_environment"].return_value = inherited.copy(), self.tools

        def configure_environment(env):
            self.assertNotIn(runner, env)
            self.assertEqual(inherited[runner], "inherited")
            return env

        def sdk_fixture(candidate, run):
            self.assertEqual((candidate / self.dll.name).read_bytes(), self.dll.read_bytes())
            self.assertEqual(
                (candidate / self.imports.name).read_bytes(), self.imports.read_bytes()
            )
            run("owned-fixture", candidate, timeout=180)
            return {"desktopFixture": {"result": "passed"}}

        host = self.accept(
            receipt_name="fixture-windows.json",
            sdk_fixture=sdk_fixture,
            c_flags=("/MT",),
            configure_environment=configure_environment,
            environment=inherited,
        )

        self.assertEqual(host, "arm64")
        self.windows["native_msvc_environment"].assert_called_once_with(
            "arm64", inherited, target_architecture="x64"
        )
        self.env["RUSTUP_AUTO_INSTALL"] = "0"
        self.headers.assert_called_once_with(self.root, env=self.env)
        self.windows["_built_artifact"].assert_called_once_with(
            self.native,
            self.env,
            self.tools,
            "x64",
            native_host="arm64",
            output_root=None,
            source_inputs=None,
            inspect=None,
            stage_extra=None,
        )
        self.assertEqual(self.command.call_args_list[2].kwargs["env"], self.env)
        candidate = self.compile_c.call_args.kwargs["cwd"]
        self.compile_c.assert_called_once_with(
            self.c_fixture,
            compiler=[self.tools / "cl.exe"],
            output=candidate / "abi.exe",
            libraries=[candidate / self.imports.name],
            include_dirs=[candidate / "include"],
            style="msvc",
            standard="c17",
            flags=("/MT",),
            env=self.env,
            cwd=candidate,
        )
        self.windows["require_pe_machine"].assert_called_once_with(candidate / "abi.exe", "x64")
        workspace = ("--workspace", "--target", windows_delivery.TARGET, "--locked", "--offline")
        self.assertEqual(
            [call.args[0] for call in self.command.call_args_list],
            [
                windows_delivery.locked_fetch_args(),
                ("cargo", "clippy", *workspace, "--all-targets", "--", "-D", "warnings"),
                ("cargo", "test", *workspace),
                (candidate / "abi.exe",),
                ("owned-fixture", candidate),
            ],
        )
        self.assertEqual(self.command.call_args_list[-2].kwargs["cwd"], candidate)
        self.assertEqual(self.command.call_args_list[-1].kwargs["cwd"], self.root)
        self.assertEqual(self.command.call_args_list[-1].kwargs["timeout"], 180)
        self.assertFalse(candidate.exists())
        record = json.loads((self.evidence / "fixture-windows.json").read_text())
        self.assertEqual(
            record,
            {
                "source": self.source,
                "workspaceFingerprint": self.fingerprint,
                "target": windows_delivery.TARGET,
                "runtime": windows_delivery.RID,
                "hostArchitecture": host,
                "supportInputs": {"SDK": "unchanged"},
                "os": windows_delivery.platform.platform(),
                "exports": self.native_receipt["exports"],
                "run": "42",
                "attempt": "3",
                "nativeBuildSha256": artifacts.file_sha256(self.native_record),
                "dllSha256": artifacts.file_sha256(self.dll),
                "desktopFixture": {"result": "passed"},
            },
        )
        exported = self.evidence / "sdk-windows" / windows_delivery.RID
        self.assertEqual(
            artifacts.hashes(artifacts.files(exported), exported),
            artifacts.hashes(artifacts.files(self.built), self.built),
        )

    def test_hashes_the_published_inventory_once_before_the_first_c_fixture(self):
        sidecar = self.built / "fixture.pdb"
        sidecar.write_bytes(b"owned sidecar")
        self.native_receipt["outputs"][sidecar.name] = artifacts.file_sha256(sidecar)
        artifacts.write_json(self.native_record, self.native_receipt)

        check = call(self.root, self.built, env=self.registry_env)

        def compile_c(*_args, **_options):
            self.assertEqual(self.inventory.call_args_list.count(check), 1)

        self.compile_c.side_effect = compile_c
        self.accept(workspace_checks=False)
        self.assertEqual(self.inventory.call_args_list.count(check), 2)
        self.compile_c.assert_called_once()

    def test_rejects_a_link_to_accepted_dll_bytes_before_running_c(self):
        other = self.root / self.dll.name
        self.dll.rename(other)
        symlink_or_skip(self, self.dll, other)

        with self.assertRaisesRegex(ValueError, "ordinary Windows native file"):
            self.accept(workspace_checks=False)
        self.compile_c.assert_not_called()

    def test_rejects_a_changed_copy_before_running_c(self):
        copyfileobj = shutil.copyfileobj

        def corrupt(source, target):
            copyfileobj(source, target)
            if Path(source.name) == self.dll:
                target.seek(0)
                target.write(b"unverified DLL")

        with (
            patch.object(windows.shutil, "copyfileobj", side_effect=corrupt),
            self.assertRaisesRegex(ValueError, "Staged Windows files changed"),
        ):
            self.accept(workspace_checks=False)
        self.compile_c.assert_not_called()

    def test_rechecks_outputs_after_dependency_proof_and_both_image_copies(self):
        native_bytes = self.dll.read_bytes()
        copyfileobj = shutil.copyfileobj

        def change_after_dependency_proof(*_args, **_options):
            self.dll.write_bytes(b"different installed DLL")
            return {}

        def change_during_copy(source, target):
            copyfileobj(source, target)
            if Path(source.name) == self.imports:
                self.dll.write_bytes(b"different installed DLL")

        for mutation in (
            patch.object(self.native, "dependency_provenance", change_after_dependency_proof),
            patch.object(windows.shutil, "copyfileobj", side_effect=change_during_copy),
        ):
            with (
                mutation,
                self.assertRaisesRegex(ValueError, "Windows native artifact differs"),
            ):
                self.accept(workspace_checks=False)
            self.compile_c.assert_not_called()
            self.dll.write_bytes(native_bytes)

    def test_selected_products_keep_independent_builds_and_hosted_exports(self):
        def source_inputs():
            return self.native_receipt["inputs"]

        def inspect(_library):
            return self.native_contract

        def stage_extra(stage, _notices):
            (stage / "include").mkdir()

        for product in ("recognition", "rendering"):
            with self.subTest(product=product):
                self.verify_receipt.reset_mock()
                self.native.dependency_provenance.reset_mock()
                output_root = self.output / "windows" / product
                built = output_root / windows_delivery.RID
                shutil.copytree(self.built, built)
                self.windows["_built_artifact"].side_effect = lambda *args, **kwargs: (
                    self.published_build(built, sentinel.receipt_tool, self.native_contract)
                )
                receipt_name = f"fixture-{product}-windows.json"
                self.accept(
                    product=product,
                    receipt_name=receipt_name,
                    source_inputs=source_inputs,
                    inspect=inspect,
                    stage_extra=stage_extra,
                )

                self.assertEqual(self.product.call_args, call(self.root, product))
                self.assertEqual(self.headers.call_args, call(self.root, env=self.env))
                options = {
                    "output_root": output_root,
                    "source_inputs": source_inputs,
                }
                self.assertEqual(
                    self.windows["_built_artifact"].call_args,
                    call(
                        self.native,
                        self.env,
                        self.tools,
                        "x64",
                        native_host="arm64",
                        inspect=inspect,
                        stage_extra=stage_extra,
                        **options,
                    ),
                )
                verification_args = (
                    self.native,
                    built,
                    "x64",
                    self.native_receipt,
                )
                verification_options = {
                    "source_inputs": source_inputs,
                    "dependency_proof": ANY,
                    "environment": self.registry_env,
                    "receipt_tool": sentinel.receipt_tool,
                    "expected_receipt_sha256": artifacts.file_sha256(self.native_record),
                    "verified_contract": self.native_contract,
                }
                candidate = self.compile_c.call_args.kwargs["cwd"]
                self.assertEqual(
                    self.verify_receipt.call_args_list,
                    [
                        call(
                            *verification_args,
                            **verification_options,
                            stage_images=(candidate / self.dll.name, candidate / self.imports.name),
                            before_staging=ANY,
                        ),
                        call(*verification_args, **verification_options),
                    ],
                )
                self.assertEqual(
                    self.native.dependency_provenance.call_args_list,
                    [
                        call(
                            self.env,
                            targets=[windows_delivery.TARGET],
                            notice_env=self.registry_env,
                        )
                    ]
                    * 2,
                )
                exported = self.evidence / "sdk-windows" / product / windows_delivery.RID
                self.assertEqual((exported / self.dll.name).read_bytes(), self.dll.read_bytes())
                self.assertTrue((self.evidence / receipt_name).is_file())

    def batch_fixture(self):
        stack = self.enterContext(ExitStack())
        inputs = {
            windows.PE_INSPECTOR.as_posix(): "pe digest",
            windows_delivery.rust_tools.C_HEADER_SOURCE.as_posix(): "header tool digest",
            windows_delivery.rust_tools.PE_HEADER_SOURCE.as_posix(): "pe header tool digest",
            windows_delivery.CARGO_BUILD_RECEIPT.as_posix(): "receipt tool digest",
        }
        self.windows["tool_inputs"].return_value = inputs
        stack.enter_context(patch.object(windows_delivery.rust_tools, "select_build_rustc"))
        opened, closed = [], []

        def helper(name):
            resources = ExitStack()
            opened.append(name)
            resources.callback(closed.append, name)
            return resources

        stack.enter_context(
            patch.object(windows, "pe_inspector", side_effect=lambda **_: helper("PE"))
        )
        stack.enter_context(
            patch.object(windows, "_cargo_receipt", side_effect=lambda *_, **__: helper("Cargo"))
        )
        products = {}
        for kind in ("recognition", "rendering"):
            ffi = self.root / "crates" / kind
            fixture = ffi / "tests/c/abi.c"
            fixture.parent.mkdir(parents=True)
            fixture.write_text(f"{kind} C fixture")
            rust = ffi / "lib.rs"
            rust.write_text(f"{kind} Rust source")
            extra_source = self.root / f"{kind}.toml"
            extra_source.write_text(f"{kind} extra source")
            header = ffi / "include" / f"{kind}.h"
            header.parent.mkdir()
            header.write_text(f"{kind} generated header")
            native = SimpleNamespace(
                root=self.root,
                ffi=ffi,
                package=kind + "-ffi",
                compiler=self.native.compiler,
                library=kind,
                symbol_prefix=kind + "_",
                abi_headers=lambda *, windows, header=header: [header],
                build_sources=lambda rust=rust, header=header: artifacts.hashes(
                    [rust, header], self.root
                ),
                dependency_provenance=lambda *_args, **_options: {},
            )
            acceptance = windows_delivery.X64Acceptance(
                product=kind,
                c_fixture=fixture.relative_to(self.root).as_posix(),
                source_inputs=lambda native=native, extra_source=extra_source: (
                    native.build_sources() | artifacts.hashes([extra_source], self.root)
                ),
                receipt_name=f"{kind}.json",
            )
            contract = windows.PEContract(
                {"exports": [kind + "_abi_version"]}, {kind + "_abi_version": 1}
            )
            products[kind] = SimpleNamespace(
                acceptance=acceptance,
                built=self.output / "windows" / kind / windows_delivery.RID,
                fixture=fixture,
                header=header,
                rust=rust,
                extra_source=extra_source,
                native=native,
                contract=contract,
            )

        def build(native, *_args, source_inputs, receipt_tool, **_options):
            product = products[native.library]
            built = product.built
            built.mkdir(parents=True)
            (built / f"{native.library}.dll").write_text(f"{native.library} DLL")
            (built / f"{native.library}.dll.lib").write_text(f"{native.library} import lib")
            receipt = self.native_receipt | {
                "inputs": source_inputs(),
                "outputs": artifacts.hashes(artifacts.files(built), built),
                "abiVersions": product.contract.abi_versions,
                "inspection": product.contract.inspection,
                "exports": product.contract.inspection["exports"],
                "toolInputs": inputs,
            }
            artifacts.write_json(built / "native-build.json", receipt)
            return self.published_build(built, receipt_tool, product.contract)

        self.product.side_effect = lambda _root, kind: products[kind].native
        self.windows["_built_artifact"].side_effect = build
        return products, opened, closed

    def test_accepts_distinct_products_after_one_shared_setup(self):
        products, opened, closed = self.batch_fixture()
        original_headers = {
            product.header: product.header.read_text() for product in products.values()
        }

        def generate(_root, *, env):
            for header, text in original_headers.items():
                header.write_text(f"{text} after generation")

        self.headers.side_effect = generate

        def compile_c(source, *, include_dirs, libraries, cwd, **_options):
            product = next(product for product in products.values() if product.fixture == source)
            self.assertEqual(
                (include_dirs[0] / product.header.name).read_text(), product.header.read_text()
            )
            self.assertEqual(libraries[0].read_text(), f"{product.native.library} import lib")
            self.assertTrue(cwd.is_dir())

        self.compile_c.side_effect = compile_c
        host = windows_delivery.accept_x64_batch(
            self.root, [product.acceptance for product in products.values()], environment=self.env
        )

        self.assertEqual(host, "arm64")
        self.headers.assert_called_once_with(self.root, env=self.env)
        self.windows["native_msvc_environment"].assert_called_once()
        self.support_inventory.assert_called_once_with(self.root, self.env)
        self.assertEqual(opened, ["PE", "Cargo"])
        self.assertEqual(closed, ["Cargo", "PE"])
        self.assertEqual(
            [call.args[0][1] for call in self.command.call_args_list if call.args[0][0] == "cargo"],
            ["fetch", "clippy", "test"],
        )
        candidates = [call.kwargs["cwd"] for call in self.compile_c.call_args_list]
        self.assertEqual(len(set(candidates)), 2)
        self.assertFalse(any(path.exists() for path in candidates))
        build_calls = self.windows["_built_artifact"].call_args_list
        first, second = [call.kwargs for call in build_calls]
        self.assertIs(first["receipt_tool"], second["receipt_tool"])
        for kind, product in products.items():
            evidence = json.loads((self.evidence / f"{kind}.json").read_text())
            export = self.evidence / "sdk-windows" / kind / windows_delivery.RID
            self.assertEqual(evidence["exports"], product.contract.inspection["exports"])
            self.assertEqual(
                evidence["nativeBuildSha256"], artifacts.file_sha256(export / "native-build.json")
            )
            self.assertEqual(evidence["dllSha256"], artifacts.file_sha256(export / f"{kind}.dll"))
            self.assertEqual(self.support.return_value, evidence["supportInputs"])

    def test_batch_rejects_mutated_inputs_for_a_later_product(self):
        products, opened, closed = self.batch_fixture()
        first, second = products.values()
        for name in ("fixture", "rust", "extra_source", "header"):
            with self.subTest(name=name):
                target = getattr(second, name)
                original = target.read_bytes()

                def mutate(_candidate, _run):
                    target.write_bytes(b"fixture mutated a later product")
                    return {}

                with self.assertRaisesRegex(ValueError, "SDK product inputs changed"):
                    windows_delivery.accept_x64_batch(
                        self.root,
                        [replace(first.acceptance, sdk_fixture=mutate), second.acceptance],
                    )
                self.windows["_built_artifact"].assert_called_once()
                self.assertEqual(opened, ["PE", "Cargo"])
                self.assertEqual(closed, ["Cargo", "PE"])
                self.assertFalse(self.evidence.exists())
                self.assertFalse(self.compile_c.call_args.kwargs["cwd"].exists())
                self.assertFalse(second.built.exists())
                target.write_bytes(original)
                shutil.rmtree(first.built)
                self.windows["_built_artifact"].reset_mock()
                opened.clear()
                closed.clear()

    def test_batch_checks_each_product_minimum_windows_build_before_setup(self):
        acceptances = [
            windows_delivery.X64Acceptance(product="recognition", c_fixture=self.c_fixture.name),
            windows_delivery.X64Acceptance(
                product="rendering", c_fixture=self.c_fixture.name, minimum_windows_build=26100
            ),
        ]
        with (
            patch.object(windows_delivery.sys, "platform", "win32"),
            patch.object(
                windows_delivery.sys,
                "getwindowsversion",
                create=True,
                return_value=SimpleNamespace(build=22621),
            ),
            self.assertRaisesRegex(ValueError, "Windows build 26100"),
        ):
            windows_delivery.accept_x64_batch(self.root, acceptances)
        self.windows["native_msvc_environment"].assert_not_called()

    def test_build_only_skips_the_runtime_gate_and_evidence(self):
        del self.env["VM_RUNNER_SOURCE_FINGERPRINT"]
        self.assertEqual(self.accept(c_fixture=None, build_only=True), "arm64")
        self.windows["_built_artifact"].assert_called_once()
        self.verify_receipt.assert_not_called()
        self.compile_c.assert_not_called()
        self.command.assert_called_once()
        self.assertEqual(self.support.call_count, 2)
        self.assertFalse(self.evidence.exists())

    def test_c_only_can_leave_workspace_checks_and_publication_to_the_caller(self):
        self.accept(workspace_checks=False, c_standard="c11")
        self.assertEqual(self.compile_c.call_args.kwargs["standard"], "c11")
        self.assertEqual(len(self.command.call_args_list), 2)
        self.assertEqual(
            self.command.call_args_list[0].args[0], windows_delivery.locked_fetch_args()
        )
        self.assertFalse(self.evidence.exists())

    def test_dependency_proof_runs_after_fetch_and_stops_an_invalid_build(self):
        def verify(env):
            self.command.assert_called_once_with(
                windows_delivery.locked_fetch_args(),
                cwd=self.root,
                env=env,
                check=True,
                timeout=None,
            )
            self.assertEqual(env["PROOF_MODE"], "test")
            raise ValueError("Wrong locked dependency")

        with self.assertRaisesRegex(ValueError, "Wrong locked dependency"):
            self.accept(
                configure_environment=lambda env: env | {"PROOF_MODE": "test"},
                validate_dependencies=verify,
            )
        self.headers.assert_not_called()
        self.windows["_built_artifact"].assert_not_called()

    def test_multiple_fixtures_share_verified_headers_and_run_in_separate_directories(self):
        consumer = self.root / "independent.c"
        consumer.write_bytes(b"independent fixture")
        working_dirs = []

        def arguments(source, work):
            self.assertTrue(work.is_dir())
            working_dirs.append(work)
            return (work / "store",) if source == self.c_fixture else (work,)

        def compile_c(source, *, include_dirs, libraries, env, cwd, **kwargs):
            self.assertEqual(
                include_dirs[0].joinpath("windows/fixture.h").read_bytes(),
                self.public_header.read_bytes(),
            )
            self.assertEqual(libraries[0].read_bytes(), self.imports.read_bytes())
            self.assertEqual(env["SQLITE_MODE"], "bundled")
            self.assertTrue(cwd.is_dir())

        self.compile_c.side_effect = compile_c
        self.accept(
            additional_c_fixtures=(consumer.name,),
            c_arguments=arguments,
            configure_environment=lambda env: env | {"SQLITE_MODE": "bundled"},
            workspace_checks=False,
        )
        self.assertEqual(
            [call.args[0] for call in self.compile_c.call_args_list], [self.c_fixture, consumer]
        )
        first, second = working_dirs
        self.assertNotEqual(first, second)
        self.assertEqual(
            [call.kwargs["cwd"] for call in self.compile_c.call_args_list], [first, second]
        )
        self.assertEqual(
            [call.args[0] for call in self.command.call_args_list[1:]],
            [(first.parent / "abi.exe", first / "store"), (second.parent / "abi-2.exe", second)],
        )
        self.assertFalse(first.exists() or second.exists())

    def test_rejects_fixture_duplicates(self):
        with self.assertRaisesRegex(ValueError, "distinct C fixtures"):
            self.accept(additional_c_fixtures=(self.c_fixture.name,))
        self.windows["_built_artifact"].assert_not_called()

    def test_does_not_compile_against_wrong_receipt_header(self):
        self.public_header.write_bytes(b"different header")
        with self.assertRaisesRegex(ValueError, "Native staging changed"):
            self.accept()
        self.compile_c.assert_not_called()

    def test_requires_packaged_headers_to_match_source_before_running_c(self):
        published = self.built / "include/windows/fixture.h"
        published.parent.mkdir(parents=True)
        published.write_bytes(b"changed package header")
        self.native_receipt["outputs"].update(artifacts.hashes([published], self.built))
        artifacts.write_json(self.native_record, self.native_receipt)
        with self.assertRaisesRegex(ValueError, "Native staging changed"):
            self.accept()
        self.compile_c.assert_not_called()

        published.write_bytes(self.public_header.read_bytes())
        self.native_receipt["outputs"].update(artifacts.hashes([published], self.built))
        artifacts.write_json(self.native_record, self.native_receipt)
        self.accept()
        self.compile_c.assert_called_once()

    def test_c_fixture_cannot_introduce_an_unverified_header_for_the_next_fixture(self):
        consumer = self.root / "independent.c"
        consumer.write_bytes(b"independent fixture")

        def inject_header(command, *, cwd, **kwargs):
            if isinstance(command[0], Path):
                (cwd.parent / "include" / "surprise.h").write_bytes(b"unverified header")

        self.command.side_effect = inject_header
        with self.assertRaisesRegex(ValueError, "Staged Windows files changed"):
            self.accept(additional_c_fixtures=(consumer.name,))
        self.compile_c.assert_called_once()

    def test_capture_requires_fingerprint_by_default_and_checks_captured_run_commit(self):
        del self.env["VM_RUNNER_SOURCE_FINGERPRINT"]
        with self.assertRaisesRegex(ValueError, "workspace SHA-256"):
            self.accept()
        self.windows["_built_artifact"].assert_not_called()
        with patch.dict(self.env, GITHUB_SHA="c" * 40):
            with self.assertRaisesRegex(ValueError, "differs from the Actions revision"):
                self.accept(require_fingerprint=False)
        self.windows["_built_artifact"].assert_not_called()
        self.accept(require_fingerprint=False, receipt_name="fixture-windows.json")
        record = json.loads((self.evidence / "fixture-windows.json").read_text())
        self.assertIsNone(record["workspaceFingerprint"])

    def test_rejects_staged_dll_mutation_before_sdk_fixture(self):
        def change_dll(command, *, cwd, **kwargs):
            if isinstance(command[0], Path):
                (cwd / self.dll.name).write_bytes(b"changed")

        self.command.side_effect = change_dll
        with self.assertRaisesRegex(ValueError, "Staged Windows files changed"):
            self.accept(receipt_name="fixture-windows.json", sdk_fixture=self.never_run)
        self.assertFalse(self.evidence.exists())

    def test_rechecks_staged_import_library_after_sdk_fixture(self):
        def change_imports(candidate, run):
            (candidate / self.imports.name).write_bytes(b"changed")
            return {}

        with self.assertRaisesRegex(ValueError, "Staged Windows files changed"):
            self.accept(receipt_name="fixture-windows.json", sdk_fixture=change_imports)
        self.assertFalse(self.evidence.exists())

    def test_rejects_installed_dll_mutation_after_sdk_fixture(self):
        def change_dll(candidate, run):
            self.dll.write_bytes(b"different installed DLL")
            return {}

        with self.assertRaisesRegex(ValueError, "artifact differs from its receipt"):
            self.accept(receipt_name="fixture-windows.json", sdk_fixture=change_dll)
        self.assertFalse(self.evidence.exists())

    def test_rejects_replaced_build_and_receipt_before_first_c_fixture(self):
        def replace_build(command, **_):
            if command[:2] == ("cargo", "test"):
                self.dll.write_bytes(b"different installed DLL")
                outputs = artifacts.hashes((self.dll, self.imports), self.built)
                artifacts.write_json(self.native_record, self.native_receipt | {"outputs": outputs})

        self.command.side_effect = replace_build
        with self.assertRaisesRegex(ValueError, "Windows native receipt changed"):
            self.accept(receipt_name="fixture-windows.json")
        self.compile_c.assert_not_called()
        self.assertFalse(self.evidence.exists())

    @unittest.skipIf(os.name == "nt", "creating symlinks on Windows can require privileges")
    def test_rejects_output_directory_linked_outside_the_build_root(self):
        def move_build(command, **_):
            if command[:2] == ("cargo", "test"):
                parent = self.built.parent
                outside = self.root / "other-build"
                parent.rename(outside)
                parent.symlink_to(outside, target_is_directory=True)

        self.command.side_effect = move_build
        with self.assertRaisesRegex(ValueError, "output must stay in the SDK native build"):
            self.accept(receipt_name="fixture-windows.json")
        self.compile_c.assert_not_called()
        self.assertFalse(self.evidence.exists())

    def test_rejects_raw_native_receipt_mutation_even_without_export(self):
        def change_receipt(candidate, run):
            with self.native_record.open("ab") as output:
                output.write(b"\n")
            return {}

        with self.assertRaisesRegex(ValueError, "Windows native receipt changed"):
            self.accept(sdk_fixture=change_receipt)
        self.assertFalse(self.evidence.exists())

    def test_rejects_raw_receipt_mutation_during_final_cargo_verification(self):
        verify_units = self.windows["verify_units"]

        def change_receipt(*_args, **_options):
            if verify_units.call_count == 2:
                with self.native_record.open("ab") as output:
                    output.write(b"\n")

        verify_units.side_effect = change_receipt
        with self.assertRaisesRegex(ValueError, "Windows native receipt changed"):
            self.accept(receipt_name="fixture-windows.json")
        self.assertFalse(self.evidence.exists())

    def test_rechecks_source_and_c_input_after_sdk_fixture(self):
        for changed in ("source", "support", "C fixture"):
            with self.subTest(changed=changed):
                self.env["VM_RUNNER_SOURCE_FINGERPRINT"] = self.fingerprint
                self.support.return_value = {"SDK": "unchanged"}
                self.c_fixture.write_bytes(b"fixture source")

                def change_inputs(candidate, run):
                    if changed == "source":
                        self.env["VM_RUNNER_SOURCE_FINGERPRINT"] = "c" * 64
                    elif changed == "support":
                        self.support.return_value = {"SDK": "changed"}
                    else:
                        self.c_fixture.write_bytes(b"changed")
                    return {}

                with self.assertRaisesRegex(ValueError, "SDK inputs changed"):
                    self.accept(receipt_name="fixture-windows.json", sdk_fixture=change_inputs)
                self.assertFalse(self.evidence.exists())

    def test_sdk_fixture_cannot_replace_common_receipt_fields(self):
        with self.assertRaisesRegex(ValueError, "distinct extra receipt fields"):
            self.accept(
                receipt_name="fixture-windows.json",
                sdk_fixture=lambda candidate, run: {"source": "wrong"},
            )
        self.assertFalse(self.evidence.exists())

    def never_run(self, *args):
        self.fail("SDK fixture ran before the C result was verified")
