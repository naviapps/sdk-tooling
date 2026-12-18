import hashlib
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sdk_tooling import ffi, macos_framework, rust_tools, windows, xcframework
from sdk_tooling.__main__ import main
from sdk_tooling.artifacts import files, hashes
from sdk_tooling.consumers import c_framework
from sdk_tooling.ffi import RustCompiler
from sdk_tooling.registry_notices import RegistrySnapshot
from sdk_tooling.rust_tools import C_HEADER_SOURCE
from sdk_tooling.xcframework import MACHO_INSPECTOR, XcframeworkBuilder
from tests.cargo_build_fixtures import FIXTURE_UNIT, fixture_dependencies
from tests.filesystem_fixtures import symlink_or_skip

NATIVE_SPECIFICATION = (
    '[[native.artifacts]]\nid = "fixture"\nsymbol_prefix = "fixture_"\nminimum_macos = "26.0"\n'
)
XCFRAMEWORK_METADATA = (
    '[package.metadata.xcframework]\nbundle-identifier="org.example.fixture"\n'
    '[package.metadata.c-bindings]\nmodule="CFixture"\ngenerated=true\n'
)


class RuntimeCaptureTests(unittest.TestCase):
    def test_capture_provisions_once_and_rechecks_offline_with_the_same_compiler(self):
        root = Path.cwd()
        product = SimpleNamespace(root=root, notice_root=root / "legal/Fixture")
        compiler = RustCompiler("rustc 1.100.0", "1.100.0", "f" * 40, root, "fixture report\n")
        files = {"COPYRIGHT-library.html": b"exact bytes\r\n\xff"}
        result = subprocess.CompletedProcess(
            [],
            0,
            json.dumps(
                {
                    "compiler": dict(compiler._asdict(), sysroot=str(root)),
                    "files": {name: data.hex() for name, data in files.items()},
                }
            ).encode(),
            b"",
        )
        environment = {
            "RUSTC": "selected compiler",
            "RUSTUP_AUTO_INSTALL": "1",
            "CARGO_ENCODED_RUSTFLAGS": "fixture flags",
            "CARGO_REGISTRIES_CRATES_IO_TOKEN": "fixture credential",
            "SSH_AUTH_SOCK": "fixture socket",
        }
        with patch.object(ffi.cargo_tools, "run", return_value=result) as cargo:
            self.assertEqual(
                ffi.FfiProduct.capture_runtime_notices(product, environment), (files, compiler)
            )
            self.assertEqual(
                ffi.FfiProduct.capture_runtime_notices(product, environment, offline=True),
                (files, compiler),
            )
        online, offline = cargo.call_args_list
        for call in (online, offline):
            self.assertEqual(
                call.args, (root, "rust-runtime", ["legal/Fixture", "selected compiler"])
            )
            helper_env = call.kwargs["env"]
            self.assertEqual(helper_env["RUSTUP_AUTO_INSTALL"], "0")
            self.assertEqual(helper_env["CARGO_ENCODED_RUSTFLAGS"], "")
            self.assertEqual(helper_env["GIT_TERMINAL_PROMPT"], "0")
            self.assertNotIn("CARGO_REGISTRIES_CRATES_IO_TOKEN", helper_env)
            self.assertNotIn("SSH_AUTH_SOCK", helper_env)
        self.assertNotIn("CARGO_NET_OFFLINE", online.kwargs["env"])
        self.assertEqual(offline.kwargs["env"]["CARGO_NET_OFFLINE"], "true")


class NativeInputsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.compiler_launcher = self.write(
            "compiler/rustc.exe" if os.name == "nt" else "compiler/rustc", ""
        )
        self.compiler_launcher.chmod(0o755)
        self.build_environment = {"RUSTC": str(self.compiler_launcher)}
        self.receipt_tool = Mock()
        self.open_receipt_tool = self.enterContext(
            patch.object(
                xcframework, "cargo_build_receipt", return_value=nullcontext(self.receipt_tool)
            )
        )
        self.runtime_files = {"COPYRIGHT-library.html": b"Original compiler notice\r\n"}
        self.compiler = RustCompiler(
            "rustc 1.99.1 fixture",
            "1.99.1",
            "1" * 40,
            self.root / "sysroot",
            "rustc 1.99.1 fixture\nrelease: 1.99.1\nLLVM version: 21.0.1",
        )
        self.runtime_notices = self.enterContext(
            patch(
                "sdk_tooling.ffi.FfiProduct.capture_runtime_notices",
                return_value=(self.runtime_files, self.compiler),
            )
        )
        sources = {
            "Cargo.toml": '[workspace]\nmembers=["crates/core","crates/ffi"]\n',
            "Cargo.lock": "version = 4\n",
            "rust-toolchain.toml": '[toolchain]\nchannel="1.99.1"\n',
            "crates/ffi/Cargo.toml": '[package]\nname="fixture-ffi"\nversion="1.0.0"\n[lib]\nname="fixture"\n'
            + XCFRAMEWORK_METADATA,
            "crates/core/Cargo.toml": '[package]\nname="fixture"\n',
            "crates/ffi/module.modulemap": 'framework module CFixture {\n  umbrella header "fixture.h"\n  export *\n}\n',
            "crates/ffi/include/fixture.h": "#include <stdint.h>\n#define FIXTURE_ABI_VERSION 1u\nuint32_t fixture_abi_version(void);\n",
            "crates/ffi/src/lib.rs": "pub fn ffi() {}\n",
            "crates/core/src/lib.rs": "pub fn runtime() {}\n",
            "crates/core/src/tests.rs": "#[test] fn test_only() {}\n",
            "ThirdParty/fixture/LICENSE": "retained notice",
            "sdk-tooling.toml": NATIVE_SPECIFICATION,
        }
        for path, content in sources.items():
            self.write(path, content)
        self.registry = RegistrySnapshot(
            hashlib.sha256((self.root / "Cargo.lock").read_bytes()).hexdigest(),
            {},
            {"registry-notices.json": b"[]\n"},
            {},
            {},
            frozenset(),
        )
        self.capture_registry = self.enterContext(
            patch.object(ffi.FfiProduct, "capture_registry", return_value=self.registry)
        )
        self.builder = XcframeworkBuilder(self.root, symbol_prefix="fixture_", minimum_macos="26.0")
        self.production = [
            self.root / name for name in ("crates/ffi/src/lib.rs", "crates/core/src/lib.rs")
        ]
        self.builder.receipt.parent.mkdir()
        self.builder.receipt.write_text(
            json.dumps(
                {
                    "productionSources": [
                        p.relative_to(self.root).as_posix() for p in self.production
                    ],
                    "buildScriptInputRoots": [],
                    "buildScriptInputDirectories": [],
                }
            )
        )

    def write(self, relative, value):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, newline="\n")
        return path

    def package(self, relative, script=None):
        return {
            "manifest_path": str(self.root / relative / "Cargo.toml"),
            "targets": (
                [{"kind": ["custom-build"], "src_path": str(self.root / relative / script)}]
                if script is not None
                else []
            ),
        }

    def framework_inspection(self):
        def header_contract(_, *, symbol_prefix, **_options):
            return ["_" + symbol_prefix + "abi_version"], 1

        inspector = Mock()
        inspector.inspect_c_header.side_effect = header_contract
        source_inspector = self.enterContext(xcframework.framework_inspector())
        inspector.build_script_inputs.side_effect = source_inspector.build_script_inputs
        return inspector

    @staticmethod
    def fixture_remaps(env, *, sysroot, registry_snapshot):
        env["CARGO_ENCODED_RUSTFLAGS"] = ""
        return {}

    def accept(self, roots, *, builder=None, production=None):
        builder = self.builder if builder is None else builder
        production = self.production if production is None else production
        inputs, directories = builder._input_snapshot(production, build_script_roots=roots)
        framework = builder.artifact / "macos-arm64_x86_64" / (builder.module + ".framework")
        (framework / "Resources").mkdir(parents=True, exist_ok=True)
        (framework / "Resources/Info.plist").write_bytes(
            plistlib.dumps(
                {
                    "MinimumOSVersion": builder.minimum_macos,
                    "CFBundleIdentifier": builder.bundle_identifier,
                }
            )
        )
        (framework / builder.module).write_bytes(b"unexecuted fixture")
        version = framework / "Versions/A"
        header = builder.generated_bindings.header
        for path, data in (
            (version / "Headers" / header.name, header.read_bytes()),
            (version / "Modules/module.modulemap", builder.module_map.read_bytes()),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        dependencies = fixture_dependencies(*builder.targets)
        dependencies["roots"] = [builder.package]
        dependencies["packages"][0]["name"] = builder.package
        unit = FIXTURE_UNIT | {"name": builder.package, "targetName": builder.library}
        receipt = dict(
            schema=3,
            configuration=builder.configuration,
            productionSources=[p.relative_to(self.root).as_posix() for p in production],
            buildScriptInputRoots=roots,
            buildScriptInputDirectories=directories,
            toolInputs=builder.tool_inputs(),
            inputs=inputs,
            outputs=hashes(files(builder.artifact), self.root),
            compiler="rustc 1.99.1 fixture",
            abiVersion=1,
            abiProbeArchitecture="arm64",
            dependencies=dependencies,
            cargoBuild={target: [unit] for target in builder.targets},
        )
        builder.receipt.write_text(json.dumps(receipt))
        return receipt

    def test_ensure_reuses_one_compiled_helper_and_rebuilds_only_the_rejected_product(self):
        for name in ("Cargo.toml", "module.modulemap", "include/fixture.h", "src/lib.rs"):
            source = (self.root / "crates/ffi" / name).read_text()
            self.write(
                "crates/second/" + name.replace("fixture", "second"),
                source.replace("Fixture", "Second")
                .replace("FIXTURE", "SECOND")
                .replace("fixture", "second"),
            )
        self.write(
            "sdk-tooling.toml",
            NATIVE_SPECIFICATION
            + NATIVE_SPECIFICATION.replace("fixture", "second")
            + 'ffi = "crates/second"\nreceipt = "second-build.json"\n',
        )
        products = xcframework.xcframeworks(self.root)
        fixture = products["fixture"]
        second = products["second"]
        self.accept([])
        record = self.accept([], builder=second, production=[second.ffi / "src/lib.rs"])
        record["cargoBuild"][second.targets[0]] = [FIXTURE_UNIT]
        second.receipt.write_text(json.dumps(record))
        fixture_bytes = fixture.receipt.read_bytes()
        rebuilt_digest = "f" * 64
        report = self.root / "receipts.json"

        inspect = self.framework_inspection()
        with (
            patch.dict(os.environ, SDK_TOOLING_XCFRAMEWORK_RECEIPTS=str(report)),
            patch("sdk_tooling.c_headers.prepare_generated") as generate,
            patch.object(xcframework, "cargo_build_receipt", wraps=ffi.cargo_build_receipt),
            patch.object(xcframework, "framework_inspector", return_value=nullcontext(inspect)),
            patch.object(macos_framework, "verify_signature"),
            patch.object(
                XcframeworkBuilder,
                "probe_abi",
                side_effect=lambda *_, **__: fixture.receipt.write_bytes(fixture_bytes + b"\n"),
            ),
            patch.object(
                XcframeworkBuilder, "build", autospec=True, return_value=rebuilt_digest
            ) as build,
            patch.object(subprocess, "run", wraps=subprocess.run) as run,
        ):
            self.assertEqual(main(["xcframework", str(self.root), "--ensure"]), 0)

        generate.assert_called_once_with(self.root, product=None, verify=False)
        self.assertEqual(fixture.receipt.read_bytes(), fixture_bytes + b"\n")
        if os.name == "posix":
            self.assertEqual(report.stat().st_mode & 0o077, 0)
        self.assertEqual(
            json.loads(report.read_bytes()),
            {
                "schema": 1,
                "receipts": {
                    fixture.receipt.name: hashlib.sha256(fixture_bytes).hexdigest(),
                    second.receipt.name: rebuilt_digest,
                },
            },
        )
        commands = [call.args[0] for call in run.call_args_list]
        compiles = [command for command in commands if "sdk_cargo_build_receipt" in command]
        requests = [command[0] for command in commands if command[1:] == ["verify"]]
        self.assertEqual(len(compiles), 1)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])
        self.assertFalse(requests[0].parent.exists())
        inspect.inspect_c_header.assert_called_once()
        build.assert_called_once()
        self.assertEqual(build.call_args.args[0].module, second.module)

    def test_ensure_report_path_is_exclusive_and_only_written_after_verification(self):
        self.write(
            "sdk-tooling.toml",
            NATIVE_SPECIFICATION
            + NATIVE_SPECIFICATION.replace("fixture", "unused")
            + 'ffi = "crates/unused"\n',
        )
        self.accept([])
        report = self.root / "receipts.json"
        command = ["xcframework", str(self.root), "--ensure", "--product", "fixture"]
        with (
            patch.dict(os.environ, SDK_TOOLING_XCFRAMEWORK_RECEIPTS=str(report)),
            patch("sdk_tooling.c_headers.prepare_generated"),
            patch.object(
                xcframework,
                "framework_inspector",
                return_value=nullcontext(self.framework_inspection()),
            ),
            patch.object(
                macos_framework, "verify_signature", side_effect=ValueError("bad artifact")
            ) as signature,
            patch.object(XcframeworkBuilder, "probe_abi"),
            patch.object(XcframeworkBuilder, "build", side_effect=ValueError("rebuild failed")),
        ):
            with self.assertRaisesRegex(ValueError, "rebuild failed"):
                main(command)
            self.assertFalse(report.exists())
            signature.side_effect = None
            self.assertEqual(main(command), 0)
            existing = report.read_bytes()
            self.assertEqual(
                json.loads(existing),
                {
                    "schema": 1,
                    "receipts": {
                        self.builder.receipt.name: hashlib.sha256(
                            self.builder.receipt.read_bytes()
                        ).hexdigest()
                    },
                },
            )
            with self.assertRaises(FileExistsError):
                main(command)
            self.assertEqual(report.read_bytes(), existing)

    def test_verification_checks_bundled_declarations_against_generated_inputs(self):
        inspect = self.framework_inspection()
        version = self.builder.artifact / self.builder.framework_member / "Versions/A"
        for member in ("Headers/fixture.h", "Modules/module.modulemap"):
            with self.subTest(member=member):
                receipt = self.accept([])
                (version / member).write_bytes(b"stale generated binding")
                receipt["outputs"] = macos_framework.framework_inventory(
                    self.builder.artifact, relative_to=self.root
                )
                self.builder.receipt.write_text(json.dumps(receipt))
                with self.assertRaisesRegex(
                    ValueError, "Generated C headers or module maps differ"
                ):
                    self.builder.verify(inspector=inspect)
        inspect.inspect_c_header.assert_not_called()

    def test_verifier_uses_the_production_sources_from_the_same_receipt(self):
        accepted = self.accept([])
        inconsistent = accepted | {"productionSources": accepted["productionSources"][:-1]}
        self.builder.receipt.write_text(json.dumps(inconsistent))

        def replace_after_read():
            self.builder.receipt.write_text(json.dumps(accepted))
            return accepted["toolInputs"]

        with (
            patch.object(self.builder, "tool_inputs", side_effect=replace_after_read),
            self.assertRaisesRegex(ValueError, "Production source"),
        ):
            self.builder.verify()

    def test_offline_snapshot_binds_bundle_declarations_and_tracked_sources(self):
        accepted = self.accept([])
        manifest = "crates/ffi/Cargo.toml"
        generated_header = "crates/ffi/include/fixture.h"
        tracked = accepted["inputs"].keys() - {"sdk-tooling.toml#native", generated_header}
        (self.root / generated_header).unlink()

        def read_snapshot():
            return macos_framework.verify_framework_snapshot(
                self.builder.receipt,
                self.builder.artifact,
                relative_to=self.root,
                module=self.builder.module,
                ffi="crates/ffi",
                expected_inputs={manifest: accepted["inputs"][manifest]},
            )

        def verify_sources(record):
            macos_framework.verify_framework_source_snapshot(
                record,
                root=self.root,
                source_paths=("crates/ffi/src/lib.rs",),
                tracked_paths=tracked,
            )

        with patch.object(subprocess, "run", side_effect=AssertionError("Unexpected tool call")):
            self.assertEqual(read_snapshot(), accepted)
            verify_sources(accepted)
            for modification, diagnostic in (
                ({"schema": 2}, "Framework bytes differ"),
                (
                    {"configuration": {"module": "CFixture", "ffi": "other"}},
                    "Framework bytes differ",
                ),
                ({"outputs": {}}, "Framework bytes differ"),
                ({"inputs": {}}, "Framework source inputs differ"),
            ):
                with self.subTest(modification=modification):
                    self.builder.receipt.write_text(json.dumps(accepted | modification))
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        read_snapshot()
            with self.assertRaisesRegex(ValueError, "Framework source inputs differ"):
                verify_sources(accepted | {"productionSources": ["crates/missing.rs"]})
            self.write("crates/core/src/lib.rs", "pub fn changed() {}")
            with self.assertRaisesRegex(ValueError, "Framework source inputs differ"):
                verify_sources(accepted)

    def verify_without_tools(self, builder=None):
        inspect = self.framework_inspection()
        run = subprocess.run

        def source_inspection_only(command, **options):
            if command[1:4] != ["--edition=2024", "--crate-name", "sdk_macos_inspector"] and (
                command[1] != "--build-script-inputs"
            ):
                self.fail(f"Unexpected subprocess: {command}")
            return run(command, **options)

        with (
            patch("sdk_tooling.ffi.CargoDependencies") as cargo,
            patch.object(subprocess, "run", side_effect=source_inspection_only),
            patch.object(xcframework, "framework_inspector") as inspector,
            patch.object(macos_framework, "verify_signature"),
            patch.object(XcframeworkBuilder, "probe_abi"),
        ):
            (builder or self.builder).verify(inspector=inspect)
        inspect.inspect_c_header.assert_called_once()
        cargo.assert_not_called()
        self.runtime_notices.assert_not_called()
        self.capture_registry.assert_not_called()
        inspector.assert_not_called()

    def test_test_only_rust_edit_does_not_invalidate_production(self):
        before = self.builder.inputs()
        self.write("crates/core/src/tests.rs", "#[test] fn a_different_test() {}\n")
        self.assertEqual(self.builder.inputs(), before)

    def test_manifest_fingerprints_only_native_settings(self):
        revised = (
            '[checks]\ncommands = ["test"]\n'
            '[[native.artifacts]]\nsymbol_prefix = "fixture_"\n'
            'id = "fixture"\nminimum_macos = "26.0"\n'
            '[distribution]\nplatforms = ["macos"]\n'
        )
        self.builder = xcframework.xcframework(self.root)
        receipt = self.accept([])
        windows_inputs = self.builder.build_sources()
        self.assertEqual(self.builder.configuration["specification"], "sdk-tooling.toml")
        self.assertEqual(
            receipt["inputs"]["sdk-tooling.toml#native"], windows_inputs["sdk-tooling.toml#native"]
        )
        self.assertNotIn("sdk-tooling.toml", receipt["inputs"])
        self.write("sdk-tooling.toml", revised)
        self.verify_without_tools()
        self.assertEqual(windows_inputs, self.builder.build_sources())

        self.write("sdk-tooling.toml", revised.replace('id = "fixture"', 'id = "moved"'))
        with self.assertRaisesRegex(ValueError, "Production source"):
            self.verify_without_tools()
        self.assertNotEqual(windows_inputs, self.builder.build_sources())

    def stage_installed_c(self, *, change_during_probe=None):
        framework = (self.builder.artifact / self.builder.framework_member).relative_to(self.root)
        inspect = self.framework_inspection()
        with (
            tempfile.TemporaryDirectory() as work,
            patch.object(c_framework, "prepare_generated") as generate,
            patch.object(macos_framework, "verify_signature") as signature,
            patch.object(XcframeworkBuilder, "probe_abi", side_effect=change_during_probe) as probe,
        ):
            work = Path(work).resolve()
            c_framework._stage_generated_c(
                self.root, work, framework, self.builder.receipt, inspect
            )
            copied = work / "install" / framework.name
            inspect.inspect_c_header.assert_called_once()
            self.assertEqual(inspect.inspect_c_header.call_args.args[0], copied / "CFixture")
            signature.assert_called_once()
            self.assertEqual(signature.call_args.args[0], copied)
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args[0], copied / "CFixture")
        generate.assert_called_once_with(self.root, product="fixture", verify=True)

    def test_installed_c_accepts_the_same_manifest_inputs_as_the_producer(self):
        self.builder = xcframework.xcframework(self.root)
        self.accept([])
        with patch.object(macos_framework, "framework_inventory") as inventory:
            self.stage_installed_c()
        inventory.assert_not_called()
        manifest = self.write(
            "sdk-tooling.toml", "[checks]\ncommands = []\n" + NATIVE_SPECIFICATION
        )
        self.stage_installed_c()
        manifest.write_text(NATIVE_SPECIFICATION.replace('"26.0"', '"27.0"'))
        with self.assertRaisesRegex(ValueError, "Native build contract changed"):
            self.stage_installed_c()
        manifest.unlink()
        with self.assertRaisesRegex(ValueError, r"ordinary sdk-tooling\.toml"):
            self.stage_installed_c()

    def test_installed_c_rejects_late_changes_during_native_inspection(self):
        self.builder = xcframework.xcframework(self.root)
        outer = self.write(self.builder.artifact / "Info.plist", "retained XCFramework inventory")
        accepted = self.accept([])
        inner = self.builder.artifact / "macos-arm64_x86_64/CFixture.framework/CFixture"
        for path, changed, message in (
            (self.production[0], b"late source edit", "input bytes differ"),
            (outer, outer.read_bytes().upper(), "framework changed while staging"),
            (inner, b"late framework edit", "framework changed while staging"),
            (
                self.builder.receipt,
                json.dumps(accepted | {"compiler": "rustc 1.99.1 replaced"}).encode(),
                "receipt changed",
            ),
        ):
            with self.subTest(path=path):
                original = path.read_bytes()
                before = path.stat()

                def change(*args, **kwargs):
                    path.write_bytes(changed)
                    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))

                try:
                    with self.assertRaisesRegex(ValueError, message):
                        self.stage_installed_c(change_during_probe=change)
                finally:
                    path.write_bytes(original)

    def test_installed_c_rejects_replaced_files_even_when_their_bytes_match(self):
        self.builder = xcframework.xcframework(self.root)
        outer = self.write(self.builder.artifact / "Info.plist", "retained XCFramework inventory")
        self.accept([])
        replacement = self.write("replacement", outer.read_text())

        with self.assertRaisesRegex(ValueError, "framework changed while staging"):
            self.stage_installed_c(
                change_during_probe=lambda *_a, **_kw: replacement.replace(outer)
            )

    def test_installed_c_rejects_copy_edits_during_native_inspection(self):
        self.builder = xcframework.xcframework(self.root)
        self.accept([])

        def change_copied_framework(library, *_args, **_kwargs):
            (library.parent / "Resources/Info.plist").write_bytes(b"changed during the probe")

        with self.assertRaisesRegex(ValueError, "installed C payload changed before compilation"):
            self.stage_installed_c(change_during_probe=change_copied_framework)

    def test_installed_c_checks_copied_bytes_before_running_the_native_probe(self):
        self.builder = xcframework.xcframework(self.root)
        self.accept([])
        framework = self.builder.artifact / "macos-arm64_x86_64/CFixture.framework"
        copytree = c_framework.shutil.copytree

        def change_copy(source, destination, *args, **options):
            result = copytree(source, destination, *args, **options)
            if source == framework:
                (destination / "CFixture").write_bytes(b"changed staged copy")
            return result

        probe = Mock()
        with (
            patch.object(c_framework.shutil, "copytree", side_effect=change_copy),
            self.assertRaisesRegex(ValueError, "Native artifact differs from its receipt"),
        ):
            self.stage_installed_c(change_during_probe=probe)
        probe.assert_not_called()

    def test_installed_c_checks_the_declared_minimum_macos(self):
        self.builder = xcframework.xcframework(self.root)
        accepted = self.accept([])
        for version in ("26.0 extra", "27.1"):
            with self.subTest(version=version):
                record = accepted | {
                    "configuration": self.builder.configuration | {"minimumMacOS": version}
                }
                self.builder.receipt.write_text(json.dumps(record))
                with self.assertRaisesRegex(ValueError, "Native build contract changed"):
                    self.stage_installed_c()

        framework = self.builder.artifact / self.builder.framework_member
        info = framework / "Resources/Info.plist"
        metadata = plistlib.loads(info.read_bytes())
        info.write_bytes(plistlib.dumps(metadata | {"MinimumOSVersion": "27.1"}))
        accepted["outputs"] = macos_framework.framework_inventory(
            self.builder.artifact, relative_to=self.root
        )
        self.builder.receipt.write_text(json.dumps(accepted))
        with self.assertRaisesRegex(
            ValueError, "Framework metadata differs from the SDK minimum OS"
        ):
            self.stage_installed_c()

    def test_framework_verifier_passes_the_receipted_native_contract_once(self):
        receipt = self.accept([])
        framework = self.builder.artifact / "macos-arm64_x86_64/CFixture.framework"
        library = framework / "CFixture"
        env = {"RUSTC": "pinned-rustc"}
        inspect = self.framework_inspection()

        with (
            patch.object(
                xcframework, "framework_inspector", return_value=nullcontext(inspect)
            ) as open_inspector,
            patch.object(macos_framework, "verify_signature") as signature,
            patch.object(self.builder, "probe_abi") as probe,
        ):
            self.builder.verify(env=env)

        open_inspector.assert_called_once_with(cwd=self.root, env=env)
        self.open_receipt_tool.assert_called_once_with(
            cwd=self.root,
            env=env,
            expected_sha256=receipt["toolInputs"][ffi.CARGO_BUILD_RECEIPT.as_posix()],
        )
        self.receipt_tool.verify.assert_called_once_with(
            receipt["cargoBuild"],
            receipt["dependencies"],
            self.builder.targets,
            self.builder.package,
            self.builder.library,
        )
        inspect.inspect_c_header.assert_called_once_with(
            library,
            minimum_macos="26.0",
            install_name="@rpath/CFixture.framework/Versions/A/CFixture",
            header=self.builder.headers[0].read_bytes(),
            symbol_prefix="fixture_",
            abi_macro="FIXTURE_ABI_VERSION",
            expected_sha256=receipt["toolInputs"][MACHO_INSPECTOR.as_posix()],
            expected_header_sha256=receipt["toolInputs"][C_HEADER_SOURCE.as_posix()],
        )
        signature.assert_called_once_with(framework, env=env)
        probe.assert_called_once_with(
            library,
            env,
            expected_sha256=receipt["outputs"][library.relative_to(self.root).as_posix()],
            abi_version=1,
        )

    def test_framework_inspector_rejects_source_outside_the_build_receipt(self):
        library = self.root / "CFixture"
        env = {"RUSTC": "pinned-rustc"}
        tool_inputs = self.builder.tool_inputs()
        policy = {
            "minimum_macos": "26.0",
            "install_name": "@rpath/CFixture.framework/Versions/A/CFixture",
            "header": self.builder.headers[0].read_bytes(),
            "symbol_prefix": "fixture_",
            "abi_macro": "FIXTURE_ABI_VERSION",
        }
        digests = {
            "expected_sha256": tool_inputs[MACHO_INSPECTOR.as_posix()],
            "expected_header_sha256": tool_inputs[C_HEADER_SOURCE.as_posix()],
        }
        with (
            patch.object(rust_tools.subprocess, "run") as run,
            xcframework.framework_inspector(cwd=self.root, env=env) as verify,
        ):
            for name in digests:
                with (
                    self.subTest(digest=name),
                    self.assertRaisesRegex(
                        ValueError, "inspector source differs from the build receipt"
                    ),
                ):
                    verify.inspect_c_header(library, **policy, **(digests | {name: "0" * 64}))
            with self.assertRaisesRegex(
                ValueError, "dependency parser differs from its build input"
            ):
                verify.production_sources(
                    [],
                    root=self.root,
                    target_directory="target",
                    required="fixture.c",
                    expected_sha256=tool_inputs[MACHO_INSPECTOR.as_posix()],
                    expected_header_sha256="0" * 64,
                )
            run.assert_not_called()

    @unittest.skipUnless(sys.platform == "darwin", "Requires Xcode framework tools")
    def test_framework_stage_carries_caller_files_and_native_contract(self):
        stage = self.root / "stage"
        stage.mkdir()
        output = stage / "CFixture.xcframework"
        source = self.write("fixture.c", "unsigned int fixture_abi_version(void) { return 1u; }\n")
        slices = []
        install_name = macos_framework.framework_install_name("CFixture")
        for architecture in ("arm64", "x86_64"):
            slice_path = self.root / f"{architecture}.dylib"
            subprocess.run(
                [
                    "xcrun",
                    "clang",
                    "-target",
                    f"{architecture}-apple-macos26.0",
                    "-dynamiclib",
                    "-install_name",
                    install_name,
                    source,
                    "-o",
                    slice_path,
                ],
                check=True,
            )
            slices.append(slice_path)
        header = (
            b"#define FIXTURE_ABI_VERSION 1u\n"
            b"unsigned int fixture_abi_version(void);\n"
            b"// unsigned int fixture_windows_abi_version(void);\n"
            b"/* unsigned int fixture_undelivered(void); */\n"
        )
        module_map = b'framework module CFixture { header "public/Foo.h" export * }\n'
        notice = b"fixture notice\n"
        macos_framework.create_xcframework(
            output,
            self.root,
            module="CFixture",
            bundle_identifier="org.example.fixture",
            version="0.1.0",
            minimum_macos="26.0",
            libraries=slices,
            headers={"public/Foo.h": header},
            module_map=module_map,
            notices=notice,
        )
        framework = output / "macos-arm64_x86_64/CFixture.framework"
        self.assertEqual((framework / "Headers/public/Foo.h").read_bytes(), header)
        self.assertEqual((framework / "Modules/module.modulemap").read_bytes(), module_map)
        self.assertEqual((framework / "Resources/ThirdPartyNotices.txt").read_bytes(), notice)
        self.assertEqual((framework / "Versions/Current").readlink(), Path("A"))
        info = plistlib.loads((framework / "Resources/Info.plist").read_bytes())
        self.assertEqual(info["CFBundleIdentifier"], "org.example.fixture")
        self.assertEqual(info["MinimumOSVersion"], "26.0")
        macos_framework.verify_signature(framework)
        tooling = Path(xcframework.__file__).resolve().parents[1]
        binary = (framework / "CFixture").resolve()
        rule = self.write("fixture.d", "fixture: fixture.c\n")
        tool_inputs = self.builder.tool_inputs()
        digests = {
            "expected_sha256": tool_inputs[MACHO_INSPECTOR.as_posix()],
            "expected_header_sha256": tool_inputs[C_HEADER_SOURCE.as_posix()],
        }
        policy = {"minimum_macos": "26.0", "install_name": install_name}
        with (
            patch.object(
                rust_tools, "compile_arguments", wraps=rust_tools.compile_arguments
            ) as compile,
            rust_tools.macho_inspector(
                (tooling / MACHO_INSPECTOR).read_bytes(),
                (tooling / C_HEADER_SOURCE).read_bytes(),
            ) as inspect,
        ):
            self.assertEqual(
                inspect.production_sources(
                    [rule],
                    root=self.root,
                    target_directory="target",
                    required="fixture.c",
                    **digests,
                ),
                [self.root / "fixture.c"],
            )
            operands = {
                "header": (framework / "Headers/public/Foo.h").read_bytes(),
                "abi_macro": "FIXTURE_ABI_VERSION",
                "symbol_prefix": "fixture_",
                **digests,
            }
            self.assertEqual(
                inspect.inspect_c_header(binary, **policy, **operands),
                (["_fixture_abi_version"], 1),
            )
            with self.assertRaisesRegex(ValueError, "Native exports differ"):
                inspect.inspect_c_header(
                    binary,
                    **policy,
                    **(operands | {"header": operands["header"] + b"void fixture_missing(void);"}),
                )
        compile.assert_called_once()

    def test_scoped_notices_and_specification_exclude_unrelated_host_material(self):
        self.write("ThirdParty/Product/LICENSE", "product-only notice")
        self.write("ThirdParty/Core/LICENSE", "core notice")
        self.write("tools/core-native.py", "# host-owned native specification\n")
        builder = XcframeworkBuilder(
            self.root,
            symbol_prefix="fixture_",
            minimum_macos="26.0",
            notice_directory="ThirdParty/Core",
            specification="tools/core-native.py",
        )
        before = builder.inputs(self.production, build_script_roots=[])
        self.assertIn("ThirdParty/Core/LICENSE", before)
        self.assertIn("tools/core-native.py", before)
        self.assertNotIn("ThirdParty/Product/LICENSE", before)
        self.assertNotIn(
            b"product-only notice",
            builder.notices(builder.capture_notices(self.registry, self.runtime_files)),
        )
        self.write("ThirdParty/Product/LICENSE", "changed product notice")
        self.assertEqual(builder.inputs(self.production, build_script_roots=[]), before)
        self.write("tools/core-native.py", "# changed build policy\n")
        self.assertNotEqual(builder.inputs(self.production, build_script_roots=[]), before)

    def test_cargo_version_can_be_declared_locally_or_inherited(self):
        self.write(
            "crates/ffi/Cargo.toml",
            '[package]\nname="fixture-ffi"\nversion="0.2.0"\n' + XCFRAMEWORK_METADATA,
        )
        builder = XcframeworkBuilder(self.root, symbol_prefix="fixture_", minimum_macos="26.0")
        self.assertEqual(builder.version, "0.2.0")
        self.write(
            "crates/ffi/Cargo.toml",
            '[package]\nname="fixture-ffi"\nversion.workspace=true\n' + XCFRAMEWORK_METADATA,
        )
        self.write("Cargo.toml", '[workspace.package]\nversion="0.3.0"\n')
        builder = XcframeworkBuilder(self.root, symbol_prefix="fixture_", minimum_macos="26.0")
        self.assertEqual(builder.version, "0.3.0")

    def test_scoped_rust_provenance_is_an_input_but_not_a_notice(self):
        provenance = "ThirdParty/Core/Rust/provenance.json"
        self.write(provenance, '{"version": "1.99.1"}\n')
        self.write("ThirdParty/Core/vendor/provenance.json", "upstream notice")
        license_bytes = b"Rust license\r\nOriginal notice\r\n"
        self.write("ThirdParty/Core/Rust/LICENSE-MIT", "").write_bytes(license_bytes)
        product = ffi.FfiProduct(
            self.root, symbol_prefix="fixture_", notice_directory="ThirdParty/Core"
        )

        self.runtime_files.update(
            {"provenance.json": b'{"version": "1.99.1"}\n', "LICENSE-MIT": license_bytes}
        )
        notices = product.notices(product.capture_notices(self.registry, self.runtime_files))
        self.assertNotIn(provenance.encode(), notices)
        self.assertIn(license_bytes, notices)
        self.assertIn(
            b"ThirdParty/Core/Rust/COPYRIGHT-library.html =====\nOriginal compiler notice\r\n",
            notices,
        )
        self.assertIn(b"ThirdParty/Core/vendor/provenance.json =====\nupstream notice", notices)
        before = product.build_sources()
        self.assertIn(provenance, before)
        self.assertNotIn("ThirdParty/Core/Rust/COPYRIGHT-library.html", before)
        self.assertFalse((self.root / "ThirdParty/Core/Rust/COPYRIGHT-library.html").exists())
        self.write(provenance, '{"version": "1.99.2"}\n')
        self.assertNotEqual(product.build_sources(), before)

    def test_runtime_edit_or_new_module_connection_invalidates(self):
        before = self.builder.inputs()
        self.write("crates/core/src/new.rs", "pub fn new_runtime() {}")
        self.assertEqual(self.builder.inputs(), before)
        self.write("crates/core/src/lib.rs", "mod new; pub use new::new_runtime;\n")
        self.assertNotEqual(self.builder.inputs(), before)

    def test_notices_include_hidden_material_but_ignore_finder_metadata(self):
        before = self.builder.inputs()
        self.write("ThirdParty/.DS_Store", "Finder metadata")
        self.assertEqual(self.builder.inputs(), before)
        self.write("ThirdParty/fixture/.hidden-notice", "upstream notice")
        self.assertNotEqual(self.builder.inputs(), before)
        self.assertIn("ThirdParty/fixture/.hidden-notice", self.builder.inputs())
        before = self.builder.inputs()
        (self.root / "ThirdParty/fixture/LICENSE").unlink()
        self.assertNotEqual(self.builder.inputs(), before)

    def test_receipt_source_cannot_escape_the_sdk(self):
        self.builder.receipt.write_text(
            json.dumps(
                {
                    "productionSources": ["../foreign.rs"],
                    "buildScriptInputRoots": [],
                    "buildScriptInputDirectories": [],
                }
            )
        )
        with self.assertRaisesRegex(ValueError, "escapes"):
            self.builder.inputs()

    def test_native_receipts_track_shared_and_platform_specific_tooling(self):
        tooling = self.root / "tooling"
        package = tooling / "sdk_tooling"
        package.mkdir(parents=True)
        expected_shared = {
            "artifacts.py",
            "c_abi.py",
            "c_compiler.py",
            "c_headers.py",
            "cargo.py",
            "cargo_build.py",
            "cargo_tools.py",
            "ffi.py",
            "git_context.py",
            "git_sources.py",
            "manifest.py",
            "native_plan.py",
            "registry_notices.py",
            "registry_sources.py",
            "rust_tools.py",
            "runtime_notices.py",
        }
        windows_sources = {"windows.py", "windows_msvc.py", "workspaces.py"}
        for name in expected_shared | windows_sources | {"xcframework.py", "macos_framework.py"}:
            (package / name).write_text(name, encoding="utf-8")
        catalog = package / "rust-notices"
        snapshot = catalog / "1.100.0" / "provenance.json"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_bytes(b"bundled notice provenance")
        expected_shared.add(snapshot.relative_to(package).as_posix())
        mac_inspector = tooling / MACHO_INSPECTOR
        mac_inspector.parent.mkdir(parents=True)
        mac_inspector.write_text("Mach-O inspector", encoding="utf-8")
        inspector = tooling / windows.PE_INSPECTOR
        inspector.parent.mkdir(parents=True)
        inspector.write_text("inspector", encoding="utf-8")
        pe_header = tooling / rust_tools.PE_HEADER_SOURCE
        pe_header.write_text("PE header parser", encoding="utf-8")
        cargo_receipt = tooling / ffi.CARGO_BUILD_RECEIPT
        cargo_receipt.parent.mkdir(parents=True)
        cargo_receipt.write_text("Cargo build receipt verifier", encoding="utf-8")
        expected_shared.add(ffi.CARGO_BUILD_RECEIPT.as_posix())
        declarations = tooling / "crates/c-declarations"
        (declarations / "src").mkdir(parents=True)
        declaration_sources = {
            path.relative_to(tooling).as_posix(): path
            for path in (
                declarations / "Cargo.toml",
                declarations / "src/lib.rs",
                declarations / "src/main.rs",
                declarations / "src/output.rs",
                declarations / "src/render.rs",
            )
        }
        declaration_sources["crates/c-declarations/Cargo.lock"] = tooling / "Cargo.lock"
        declaration_sources["crates/pinned_tools.rs"] = tooling / "crates/pinned_tools.rs"
        for key, path in declaration_sources.items():
            path.write_text(key, encoding="utf-8")
        expected_shared.update(declaration_sources)
        runtime = tooling / "crates/rust-runtime"
        (runtime / "src").mkdir(parents=True)
        runtime_sources = {
            path.relative_to(tooling).as_posix(): path
            for path in (
                tooling / "Cargo.toml",
                tooling / "Cargo.lock",
                runtime / "Cargo.toml",
                runtime / "src/lib.rs",
                runtime / "src/main.rs",
            )
        }
        for key, path in runtime_sources.items():
            if not path.exists():
                path.write_text(key, encoding="utf-8")
        expected_shared.update(runtime_sources)
        registry = tooling / "crates/cargo-registry"
        (registry / "src").mkdir(parents=True)
        registry_sources = {
            path.relative_to(tooling).as_posix(): path
            for path in (
                registry / "Cargo.toml",
                registry / "src/lib.rs",
                registry / "src/main.rs",
                registry / "src/retained.rs",
            )
        }
        for key, path in registry_sources.items():
            path.write_text(key, encoding="utf-8")
        expected_shared.update(registry_sources)
        header_source = tooling / C_HEADER_SOURCE
        header_source.write_text("C header parser", encoding="utf-8")
        expected_shared.add(C_HEADER_SOURCE.as_posix())
        git_variables = tooling / "crates/git-repository-variables.txt"
        git_variables.write_text("GIT_DIR\n", encoding="utf-8")
        expected_shared.add(git_variables.relative_to(tooling).as_posix())
        product = ffi.FfiProduct(self.root, symbol_prefix="fixture_")
        destination = self.root / ".native-build/windows/win-x64"
        destination.mkdir(parents=True)
        (destination / "fixture.dll").write_bytes(b"fixture DLL")
        contract = windows.PEContract(
            {"machine": "0x8664", "exports": ["fixture_abi_version"], "imports": []},
            {"fixture_abi_version": 1},
        )

        def verify_windows():
            return windows.verify_artifact(product, "x64", inspect=lambda _: contract)[0]

        with (
            patch.object(ffi, "__file__", str(package / "ffi.py")),
            patch.object(windows, "__file__", str(package / "windows.py")),
            patch.object(windows, "verify_units"),
            patch.object(xcframework, "__file__", str(package / "xcframework.py")),
            patch.object(xcframework.rust_tools, "__file__", str(package / "rust_tools.py")),
            patch.object(macos_framework, "__file__", str(package / "macos_framework.py")),
        ):
            windows_inputs = windows.tool_inputs()
            mac_inputs = self.builder.tool_inputs()
            self.assertEqual(
                set(windows_inputs),
                expected_shared
                | windows_sources
                | {windows.PE_INSPECTOR.as_posix(), rust_tools.PE_HEADER_SOURCE.as_posix()},
            )
            self.assertEqual(
                set(mac_inputs),
                expected_shared
                | {
                    "xcframework.py",
                    "macos_framework.py",
                    MACHO_INSPECTOR.as_posix(),
                },
            )
            (destination / "native-build.json").write_text(
                json.dumps(
                    dict(
                        schema=2,
                        target="x86_64-pc-windows-msvc",
                        compiler="rustc " + product.compiler + " fixture",
                        inputs=product.build_sources(),
                        toolInputs=windows_inputs,
                        outputs=hashes([destination / "fixture.dll"], destination),
                        dependencies=fixture_dependencies("x86_64-pc-windows-msvc"),
                        cargoBuild={"x86_64-pc-windows-msvc": [FIXTURE_UNIT]},
                        abiVersions=contract.abi_versions,
                        abiProbeArchitecture="x64",
                        inspection=contract.inspection,
                        exports=contract.inspection["exports"],
                    )
                ),
                encoding="utf-8",
            )
            self.assertEqual(verify_windows(), destination)
            (package / "xcframework.py").write_text("new framework tool", encoding="utf-8")
            self.assertNotEqual(self.builder.tool_inputs(), mac_inputs)
            self.assertEqual(verify_windows(), destination)
            mac_inputs = self.builder.tool_inputs()
            (package / "macos_framework.py").write_text("new framework helper", encoding="utf-8")
            self.assertNotEqual(self.builder.tool_inputs(), mac_inputs)
            self.assertEqual(verify_windows(), destination)
            mac_inputs = self.builder.tool_inputs()
            mac_inspector.write_text("new Mach-O inspector", encoding="utf-8")
            self.assertNotEqual(self.builder.tool_inputs(), mac_inputs)
            self.assertEqual(verify_windows(), destination)
            mac_inspector.write_text("Mach-O inspector", encoding="utf-8")
            inspector.write_text("new PE inspector", encoding="utf-8")
            self.assertEqual(self.builder.tool_inputs(), mac_inputs)
            with self.assertRaisesRegex(ValueError, "sources or build contract"):
                verify_windows()
            inspector.write_text("inspector", encoding="utf-8")
            header_source.write_text("new C header parser", encoding="utf-8")
            self.assertNotEqual(self.builder.tool_inputs(), mac_inputs)
            with self.assertRaisesRegex(ValueError, "sources or build contract"):
                verify_windows()
            header_source.write_text("C header parser", encoding="utf-8")
            (package / "rust_tools.py").write_text("new Rust compiler setup", encoding="utf-8")
            self.assertNotEqual(self.builder.tool_inputs(), mac_inputs)
            with self.assertRaisesRegex(ValueError, "sources or build contract"):
                verify_windows()
            (package / "rust_tools.py").write_text("rust_tools.py", encoding="utf-8")
            (package / "workspaces.py").write_text("new cleanup tool", encoding="utf-8")
            self.assertEqual(self.builder.tool_inputs(), mac_inputs)
            with self.assertRaisesRegex(ValueError, "sources or build contract"):
                verify_windows()
            (package / "workspaces.py").write_text("workspaces.py", encoding="utf-8")
            pe_header.write_text("new PE header parser", encoding="utf-8")
            self.assertEqual(self.builder.tool_inputs(), mac_inputs)
            with self.assertRaisesRegex(ValueError, "sources or build contract"):
                verify_windows()
            pe_header.write_text("PE header parser", encoding="utf-8")
            cargo_receipt.write_text("new Cargo build receipt verifier", encoding="utf-8")
            self.assertNotEqual(self.builder.tool_inputs(), mac_inputs)
            with self.assertRaisesRegex(ValueError, "sources or build contract"):
                verify_windows()
            cargo_receipt.write_text("Cargo build receipt verifier", encoding="utf-8")
            for name in (
                "c_abi.py",
                "c_headers.py",
                "cargo_tools.py",
                "git_context.py",
                "git_sources.py",
                "registry_notices.py",
                "registry_sources.py",
                "runtime_notices.py",
            ):
                (package / name).write_text("new shared helper", encoding="utf-8")
                self.assertNotEqual(self.builder.tool_inputs(), mac_inputs)
                with self.assertRaisesRegex(ValueError, "sources or build contract"):
                    verify_windows()
                (package / name).write_text(name, encoding="utf-8")
            for key, path in (declaration_sources | runtime_sources | registry_sources).items():
                value = path.read_bytes()
                path.write_text("new Rust helper input", encoding="utf-8")
                self.assertNotEqual(self.builder.tool_inputs()[key], mac_inputs[key])
                with self.assertRaisesRegex(ValueError, "sources or build contract"):
                    verify_windows()
                path.write_bytes(value)
            runtime_main = runtime / "src/main.rs"
            runtime_main.rename(runtime / "main.rs")
            symlink_or_skip(self, runtime_main, runtime / "main.rs")
            with self.assertRaisesRegex(ValueError, "Rust helper requires ordinary input files"):
                self.builder.tool_inputs()
            runtime_main.unlink()
            (runtime / "main.rs").rename(runtime_main)
            git_variables.write_text("GIT_WORK_TREE\n", encoding="utf-8")
            self.assertNotEqual(self.builder.tool_inputs(), mac_inputs)
            with self.assertRaisesRegex(ValueError, "sources or build contract"):
                verify_windows()
            git_variables.write_text("GIT_DIR\n", encoding="utf-8")
            snapshot.write_bytes(b"new bundled notice provenance")
            self.assertNotEqual(self.builder.tool_inputs(), mac_inputs)
            with self.assertRaisesRegex(ValueError, "sources or build contract"):
                verify_windows()

    @unittest.skipUnless(sys.platform == "darwin", "Native framework producers require macOS")
    def test_production_sources_filter_the_real_parser_batch(self):
        first, second = self.production
        alias = self.root / "alias.rs"
        symlink_or_skip(self, alias, second.relative_to(self.root))
        generated = (self.builder.target_directory / "generated.rs").relative_to(self.root)
        upstream = self.root.parent / "upstream.rs"
        rules = ((first.relative_to(self.root), generated), (alias, second, first, upstream))
        rule_paths = [
            self.builder.target_directory / target / "release/libfixture.d"
            for target in self.builder.targets
        ]
        for path, rule in zip(rule_paths, rules, strict=True):
            path.parent.mkdir(parents=True)
            words = " ".join(str(source).replace(" ", r"\ ") for source in rule)
            path.write_text(f"output: {words}\n")
        tool_inputs = self.builder.tool_inputs()
        digests = {
            "expected_sha256": tool_inputs[MACHO_INSPECTOR.as_posix()],
            "expected_header_sha256": tool_inputs[C_HEADER_SOURCE.as_posix()],
        }
        with xcframework.framework_inspector(cwd=self.root) as inspector:
            self.assertEqual(
                self.builder._production_sources(inspector, **digests),
                sorted(self.production),
            )
            for path in rule_paths:
                path.write_text(f"output: {second.relative_to(self.root)}\n")
            with self.assertRaisesRegex(ValueError, "omits the FFI"):
                self.builder._production_sources(inspector, **digests)

    def test_local_build_script_keeps_directory_inputs_conservative(self):
        self.write("crates/core/build.rs", "fn main() {}")
        extra = self.write("crates/core/data/input.txt", "build-time input")
        roots = self.builder._build_script_roots([self.package("crates/core", "build.rs")])
        selected = self.builder.inputs(self.production, build_script_roots=roots)
        self.assertIn(extra.relative_to(self.root).as_posix(), selected)

    def test_added_build_script_input_invalidates_accepted_sources(self):
        self.write("crates/core/build.rs", "fn main() {}")
        self.write("crates/core/data/input.txt", "build-time input")
        self.accept(["crates/core"])
        before = self.builder.inputs()
        self.write("crates/core/data/added.txt", "new build-time input")
        self.assertNotEqual(self.builder.inputs(), before)

    def test_selected_script_tree_excludes_an_unrelated_workspace_script(self):
        self.write("crates/core/build.rs", "fn main() {}")
        self.write("crates/windows/Cargo.toml", '[package]\nname="unrelated"\n')
        self.write("crates/windows/build.rs", "fn main() {}")
        self.write("crates/windows/src/ui.rs", "fn old_ui() {}")
        roots = self.builder._build_script_roots(
            [self.package("crates/core", "build.rs"), self.package("crates/ffi")]
        )
        self.accept(roots)
        before = self.builder.build_sources()
        self.write("crates/windows/src/ui.rs", "fn changed_ui() {}")
        self.verify_without_tools()
        self.assertNotEqual(before, self.builder.build_sources())
        self.assertNotIn("crates/windows/src/ui.rs", self.builder.inputs())

    def test_accepted_script_input_addition_deletion_and_edits_fail_verification(self):
        self.write("crates/core/build.rs", "fn main() {}")
        original = self.write("crates/core/data/input.txt", "accepted input")
        self.accept(["crates/core"])
        self.verify_without_tools()
        for operation in ("add", "delete", "edit"):
            with self.subTest(operation=operation):
                if operation == "add":
                    added = self.write("crates/core/data/added.txt", "added input")
                elif operation == "delete":
                    original.unlink()
                else:
                    original.write_text("changed input")
                with self.assertRaisesRegex(ValueError, "Production source"):
                    self.verify_without_tools()
                if operation == "add":
                    added.unlink()
                else:
                    original.write_text("accepted input")
                self.verify_without_tools()

    def test_empty_directory_addition_and_deletion_fail_verification(self):
        self.write("crates/core/build.rs", "fn main() {}")
        empty = self.root / "crates/core/empty"
        empty.mkdir()
        self.accept(["crates/core"])
        before = self.builder.inputs()
        empty.rmdir()
        self.assertEqual(self.builder.inputs(), before)
        with self.assertRaisesRegex(ValueError, "Production source"):
            self.verify_without_tools()
        empty.mkdir()
        self.verify_without_tools()
        added = self.root / "crates/core/new-empty"
        added.mkdir()
        self.assertEqual(self.builder.inputs(), before)
        with self.assertRaisesRegex(ValueError, "Production source"):
            self.verify_without_tools()

    def test_nested_custom_script_keeps_the_package_data_in_its_inventory(self):
        self.write("crates/core/scripts/generate.rs", "fn main() {}")
        self.write("crates/core/data/input.txt", "package input outside scripts")
        roots = self.builder._build_script_roots(
            [self.package("crates/core", "scripts/generate.rs")]
        )
        self.accept(roots)
        self.assertIn("crates/core/data/input.txt", self.builder.inputs())
        self.write("crates/core/data/added.txt", "new package input")
        with self.assertRaisesRegex(ValueError, "Production source"):
            self.verify_without_tools()

    def test_disabled_script_has_no_selected_tree(self):
        self.write("crates/core/build.rs", "disabled by the package manifest")
        roots = self.builder._build_script_roots([self.package("crates/core")])
        self.accept(roots)
        self.write("crates/core/data/unrelated.txt", "not used by a script")
        self.verify_without_tools()
        self.assertEqual(roots, [])

    def test_preexisting_dep_info_keeps_the_selected_script_inventory(self):
        self.write("crates/core/build.rs", "fn main() {}")
        descriptors = [self.package("crates/core", "build.rs")]
        roots = self.builder._build_script_roots(descriptors)
        self.accept(roots)
        reused = XcframeworkBuilder(self.root, symbol_prefix="fixture_", minimum_macos="26.0")
        self.assertEqual(reused._build_script_roots(descriptors), roots)
        self.verify_without_tools(reused)
        self.write("crates/core/new-input.txt", "new input after a cached build")
        with self.assertRaisesRegex(ValueError, "Production source"):
            self.verify_without_tools(reused)

    def test_directory_added_during_a_cached_build_prevents_publication(self):
        self.write("crates/core/build.rs", "fn main() {}")
        artifacts_before = hashes(files(self.root / "Artifacts"), self.root)
        added = self.root / "crates/core/new-directory"

        def cached_build(*args, **kwargs):
            added.mkdir(exist_ok=True)
            return [], {}

        with (
            patch("sdk_tooling.xcframework.sys.platform", "darwin"),
            patch.object(self.builder, "prepare_dependencies") as dependencies,
            patch(
                "sdk_tooling.xcframework.compile_darwin_slices", side_effect=cached_build
            ) as cargo,
            patch.object(self.builder, "_production_sources", return_value=self.production),
            patch("sdk_tooling.xcframework.publish") as publish,
        ):
            graph = Mock()
            dependencies.return_value = graph, Mock()
            graph.workspace_packages = [self.package("crates/core", "build.rs")]
            graph.configure_remaps.side_effect = self.fixture_remaps
            with self.assertRaisesRegex(ValueError, "directories changed during build"):
                self.builder.build(self.build_environment, inspector=self.framework_inspection())
        cargo.assert_called_once()
        self.assertEqual(
            list(cargo.call_args.kwargs["packages_by_target"]), list(self.builder.targets)
        )
        self.assertIs(cargo.call_args.kwargs["receipt_tool"], self.receipt_tool)
        publish.assert_not_called()
        self.assertEqual(artifacts_before, hashes(files(self.root / "Artifacts"), self.root))

    def test_inspector_source_change_after_inspection_prevents_publication(self):
        self.accept([])
        accepted = hashes(files(self.root / "Artifacts"), self.root)
        before = self.builder.tool_inputs()
        inspector = MACHO_INSPECTOR.as_posix()
        self.assertIn(inspector, before)
        after = before | {inspector: "replacement"}
        with (
            patch("sdk_tooling.xcframework.sys.platform", "darwin"),
            patch.object(self.builder, "tool_inputs", side_effect=[before, after]),
            patch.object(self.builder, "prepare_dependencies") as dependencies,
            patch.object(self.builder, "_production_sources", return_value=self.production),
            patch("sdk_tooling.xcframework.compile_darwin_slices", return_value=([], {})),
            patch("sdk_tooling.xcframework.publish") as publish,
        ):
            graph = Mock()
            dependencies.return_value = graph, Mock()
            graph.workspace_packages = []
            graph.configure_remaps.side_effect = self.fixture_remaps
            with self.assertRaisesRegex(ValueError, "tooling changed during build"):
                self.builder.build(self.build_environment)
        publish.assert_not_called()
        self.assertEqual(accepted, hashes(files(self.root / "Artifacts"), self.root))

    def test_staged_framework_requires_fresh_and_unchanged_registry_and_dependency_inputs(self):
        original = b"Original archive license\r\n"
        name = "fixture-registry-1.0.0/LICENSE"
        cache_key = (
            "fixture-registry",
            "1.0.0",
            "registry+https://github.com/rust-lang/crates.io-index",
            str(self.root / "registry/src/index/fixture-registry-1.0.0/Cargo.toml"),
        )
        registry = replace(self.registry, files={name: original}, cache_ids={cache_key: "before"})
        changed_notices = replace(registry, files={name: b"Different"})
        changed_cache = replace(registry, cache_ids={cache_key: "after"})
        notice_graph, final_notice_graph = Mock(), Mock()
        graph = Mock(workspace_packages=[])
        final_graph = Mock(workspace_packages=[])
        graph.configure_remaps.side_effect = self.fixture_remaps
        accepted = hashes(files(self.root / "Artifacts"), self.root)
        libraries = [self.root / "compiled-arm64.dylib", self.root / "compiled-x86_64.dylib"]
        units = dict.fromkeys(self.builder.targets, [FIXTURE_UNIT])

        def assemble(output, *args, **kwargs):
            output.mkdir()
            (output / "Info.plist").write_bytes(b"packaged metadata")

        def verify_staged(framework, *_args, **_kwargs):
            if mutate_stage:
                path = framework.parents[1] / "Info.plist"
                replacement = path.with_suffix(".new")
                replacement.write_bytes(path.read_bytes())
                replacement.replace(path)
            return ["_fixture_abi_version"], 1

        for snapshot, provenance, mutate_stage, error in (
            (changed_notices, {}, False, "Third-party notices changed"),
            (changed_cache, {}, False, "Cargo registry inputs changed"),
            (registry, {"changed": True}, False, "SDK source or artifact changed"),
            (registry, {}, True, "Staged framework changed"),
        ):
            self.capture_registry.reset_mock()
            graph.configure_remaps.reset_mock()
            final_graph.provenance.reset_mock()
            final_graph.provenance.return_value = provenance

            def capture(_graph, _notice_graph, *, env, offline=False):
                if offline:
                    verify.assert_called_once()
                    return snapshot
                verify.assert_not_called()
                return registry

            self.capture_registry.side_effect = capture
            with (
                self.subTest(error=error),
                patch.object(xcframework.sys, "platform", "darwin"),
                patch.object(
                    self.builder,
                    "prepare_dependencies",
                    side_effect=[(graph, notice_graph), (final_graph, final_notice_graph)],
                ) as prepare,
                patch.object(self.builder, "_production_sources", return_value=self.production),
                patch.object(
                    self.builder, "_verify_framework", side_effect=verify_staged
                ) as verify,
                patch.object(
                    xcframework, "compile_darwin_slices", return_value=(libraries, units)
                ) as compile_slices,
                patch.object(xcframework, "abi_probe_architecture", return_value="arm64"),
                patch.object(macos_framework, "create_xcframework", side_effect=assemble) as create,
                patch.object(xcframework, "publish_framework") as publish,
                self.assertRaisesRegex(ValueError, error),
            ):
                self.builder.build(self.build_environment)
            self.assertIn(
                b"ThirdParty/fixture-registry-1.0.0/LICENSE =====\n" + original,
                create.call_args.kwargs["notices"],
            )
            self.assertEqual(create.call_args.kwargs["libraries"], libraries)
            self.assertFalse((self.root / "ThirdParty/fixture-registry-1.0.0").exists())
            publish.assert_not_called()
            self.assertEqual(accepted, hashes(files(self.root / "Artifacts"), self.root))
            env = compile_slices.call_args.kwargs["env"]
            self.assertEqual(prepare.call_count, 2)
            first, final = self.capture_registry.call_args_list
            self.assertEqual((first.args, first.kwargs), ((graph, notice_graph), {"env": env}))
            self.assertEqual(
                (final.args, final.kwargs),
                ((final_graph, final_notice_graph), {"env": env, "offline": True}),
            )
            self.assertIs(graph.configure_remaps.call_args.kwargs["registry_snapshot"], registry)
            if snapshot == registry:
                final_graph.provenance.assert_called_once_with(registry_snapshot=snapshot)

    def test_build_rechecks_the_selected_compiler_before_publication(self):
        selection = str(self.compiler_launcher.relative_to(self.root))
        environment = {"CARGO_BUILD_RUSTC": selection}
        accepted = hashes(files(self.root / "Artifacts"), self.root)
        graph = Mock(workspace_packages=[])
        graph.configure_remaps.side_effect = self.fixture_remaps
        notices = Mock()

        def verify_staged_framework(output, record, **_):
            self.assertEqual(record["compiler"], self.compiler.report)
            self.runtime_notices.return_value = (
                self.runtime_files,
                self.compiler._replace(report=self.compiler.report.replace("21.0.1", "21.0.2")),
            )
            return ["_fixture_abi_version"], 1

        with (
            patch.object(xcframework.sys, "platform", "darwin"),
            patch.object(
                xcframework, "framework_inspector", return_value=nullcontext(Mock())
            ) as inspector,
            patch.object(self.builder, "prepare_dependencies", return_value=(graph, notices)),
            patch.object(self.builder, "_production_sources", return_value=self.production),
            patch.object(self.builder, "_verify_framework", side_effect=verify_staged_framework),
            patch.object(xcframework, "compile_darwin_slices", return_value=([], {})) as cargo,
            patch.object(xcframework, "abi_probe_architecture", return_value="arm64"),
            patch.object(
                macos_framework,
                "create_xcframework",
                side_effect=lambda output, *a, **kw: output.mkdir(),
            ),
            patch.object(xcframework, "publish_framework") as publish,
            self.assertRaisesRegex(ValueError, "Rust compiler changed during build"),
        ):
            self.builder.build(environment)

        build_env = cargo.call_args.kwargs["env"]
        self.assertEqual(build_env["RUSTC"], str(self.compiler_launcher))
        self.assertNotIn("CARGO_BUILD_RUSTC", build_env)
        self.assertEqual(environment, {"CARGO_BUILD_RUSTC": selection})
        self.assertIs(inspector.call_args.kwargs["env"], build_env)
        self.assertIs(self.open_receipt_tool.call_args.kwargs["env"], build_env)
        self.assertEqual(graph.configure_remaps.call_args.kwargs["sysroot"], self.compiler.sysroot)
        self.assertEqual(self.runtime_notices.call_count, 2)
        for capture in self.runtime_notices.call_args_list:
            self.assertIs(capture.args[0], build_env)
        self.assertEqual(self.runtime_notices.call_args_list[-1].kwargs, {"offline": True})
        publish.assert_not_called()
        self.assertEqual(accepted, hashes(files(self.root / "Artifacts"), self.root))

    def test_validate_packaged_framework_before_publishing_and_preserve_it_on_install(self):
        framework_path = "macos-arm64_x86_64/CFixture.framework"
        baseline = self.accept([])
        provenance = baseline["dependencies"]
        graph = Mock(workspace_packages=[])
        graph.configure_remaps.return_value = provenance
        graph.provenance.return_value = provenance
        notices = Mock()
        stages = [
            ("symbols", "Native exports differ"),
            ("bindings", "Generated C headers or module maps differ"),
        ]
        if os.name != "nt":
            stages.append(("permissions", "Installed framework file identity changed"))
        if sys.platform == "darwin":
            stages.append(("FinderInfo", "Installed framework file identity changed"))
        stages.append((None, None))

        def assemble(output, *args, **kwargs):
            framework = output / framework_path
            (framework / "Resources").mkdir(parents=True)
            (framework / "Resources/Info.plist").write_bytes(
                (self.builder.artifact / framework_path / "Resources/Info.plist").read_bytes()
            )
            library = framework / "CFixture"
            library.write_bytes(b"packaged binary")
            library.chmod(0o755)
            version = framework / "Versions/A"
            (version / "Headers").mkdir(parents=True)
            (version / "Modules").mkdir()
            for name, data in kwargs["headers"].items():
                (version / "Headers" / name).write_bytes(data)
            (version / "Modules/module.modulemap").write_bytes(
                b"stale module map" if failure == "bindings" else kwargs["module_map"]
            )

        publish_framework = xcframework.publish_framework
        for failure, message in stages:
            self.open_receipt_tool.reset_mock()
            self.receipt_tool.verify.reset_mock()
            verified_receipt_bytes = []

            def inspect_library(library, **_):
                self.assertTrue(library.is_relative_to(self.root / ".native-build"))
                self.assertEqual(library.read_bytes(), b"packaged binary")
                if failure == "symbols":
                    raise ValueError("Native exports differ")
                return ["_fixture_abi_version"], 1

            def change_placed_library(bundle, receipt, destination, verify):
                def verify_changed_library():
                    library = destination / bundle.name / framework_path / "CFixture"
                    if failure == "permissions":
                        library.chmod(0o644)
                    elif failure == "FinderInfo":
                        finder_info = (b"TEXTttxt" + bytes(24)).hex()
                        subprocess.run(
                            ["xattr", "-wx", "com.apple.FinderInfo", finder_info, library],
                            check=True,
                        )
                    verify()
                    if failure is None:
                        installed_receipt = destination / receipt.name
                        data = installed_receipt.read_bytes()
                        verified_receipt_bytes.append(data)
                        installed_receipt.write_bytes(data + b"\n")

                publish_framework(bundle, receipt, destination, verify_changed_library)

            inspect = self.framework_inspection()
            inspect.inspect_c_header.side_effect = inspect_library
            with (
                self.subTest(failure=failure),
                patch("sdk_tooling.xcframework.sys.platform", "darwin"),
                patch.object(self.builder, "prepare_dependencies", return_value=(graph, notices)),
                patch.object(self.builder, "_production_sources", return_value=self.production),
                patch.object(
                    xcframework, "compile_darwin_slices", return_value=([], baseline["cargoBuild"])
                ) as compile_slices,
                patch.object(xcframework, "abi_probe_architecture", return_value="arm64"),
                patch.object(macos_framework, "create_xcframework", side_effect=assemble),
                patch.object(macos_framework, "verify_signature") as signature,
                patch.object(xcframework, "framework_inspector", return_value=nullcontext(inspect)),
                patch.object(self.builder, "probe_abi") as probe,
                patch.object(
                    xcframework, "publish_framework", side_effect=change_placed_library
                ) as publish,
                self.assertRaisesRegex(ValueError, message) if failure else nullcontext(),
            ):
                digest = self.builder.build(self.build_environment)
            inspect.inspect_c_header.assert_called_once()
            self.open_receipt_tool.assert_called_once()
            self.assertIs(compile_slices.call_args.kwargs["receipt_tool"], self.receipt_tool)
            if failure == "symbols":
                publish.assert_not_called()
                self.receipt_tool.verify.assert_not_called()
            else:
                signature.assert_called_once()
                probe.assert_called_once()
                publish.assert_called_once()
                self.receipt_tool.verify.assert_called_once()
            if failure:
                self.assertEqual(
                    baseline["outputs"], hashes(files(self.builder.artifact), self.root)
                )
                self.assertEqual(baseline, json.loads(self.builder.receipt.read_text()))
            else:
                (data,) = verified_receipt_bytes
                self.assertEqual(digest, hashlib.sha256(data).hexdigest())
                self.assertEqual(self.builder.receipt.read_bytes(), data + b"\n")

    def test_unsafe_or_output_overlapping_input_roots_are_rejected(self):
        for name in (".git", "Artifacts", "target", ".native-build", "crates/core/output"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        for relative in (
            ".",
            "..",
            "../foreign",
            str(self.root),
            "crates/../core",
            "crates//core",
            ".git",
            "Artifacts",
            "target",
            ".native-build",
            "target/native/child",
        ):
            with self.subTest(root=relative), self.assertRaises(ValueError):
                self.builder.inputs(self.production, build_script_roots=[relative])
        builder = XcframeworkBuilder(
            self.root,
            symbol_prefix="fixture_",
            minimum_macos="26.0",
            target_directory="crates/core/output",
        )
        with self.assertRaisesRegex(ValueError, "overlaps"):
            builder.inputs(self.production, build_script_roots=["crates/core"])

    def test_custom_script_cannot_escape_its_package_input_root(self):
        self.write("crates/shared/build.rs", "fn main() {}")
        for script in ("../shared/build.rs", str(self.root / "crates/shared/build.rs")):
            with (
                self.subTest(script=script),
                self.assertRaisesRegex(ValueError, "package input root"),
            ):
                self.builder._build_script_roots([self.package("crates/core", script)])

    def test_case_aliases_of_existing_output_and_metadata_roots_are_rejected(self):
        target = self.root / "target"
        target.mkdir()
        alias = self.root / "TARGET"
        if not alias.exists() or not alias.samefile(target):
            self.skipTest("Requires a case-insensitive source filesystem")
        for name, alias_name in (
            ("target", "TARGET"),
            (".git", ".GIT"),
            ("Artifacts", "aRTIFACTS"),
            (".native-build", ".NATIVE-BUILD"),
        ):
            (self.root / name / "nested").mkdir(parents=True, exist_ok=True)
            for relative in (alias_name, alias_name + "/nested"):
                with self.subTest(root=relative), self.assertRaisesRegex(ValueError, "overlaps"):
                    self.builder.inputs(self.production, build_script_roots=[relative])

    def test_case_alias_of_parent_of_uncreated_output_is_rejected(self):
        source = self.root / "crates/core"
        alias = self.root / "CRATES/CORE"
        if not alias.exists() or not alias.samefile(source):
            self.skipTest("Requires a case-insensitive source filesystem")
        for relative, output in (
            ("crates/core", "CRATES/CORE/uncreated/native"),
            ("CRATES/CORE", "crates/core/uncreated/native"),
        ):
            with self.subTest(root=relative, output=output):
                builder = XcframeworkBuilder(
                    self.root,
                    symbol_prefix="fixture_",
                    minimum_macos="26.0",
                    target_directory=output,
                )
                self.assertFalse(builder.target_directory.exists())
                with self.assertRaisesRegex(ValueError, "overlaps"):
                    builder.inputs(self.production, build_script_roots=[relative])

    def test_distinct_case_variants_on_case_sensitive_filesystem_remain_valid(self):
        (self.root / "target").mkdir()
        distinct = self.root / "TARGET"
        if distinct.exists():
            self.skipTest("Requires a case-sensitive source filesystem")
        distinct.mkdir()
        self.write("TARGET/input.txt", "distinct source directory")
        selected = self.builder.inputs(self.production, build_script_roots=["TARGET"])
        self.assertIn("TARGET/input.txt", selected)

    def test_selected_tree_rejects_file_and_directory_symlinks(self):
        self.write("crates/core/build.rs", "fn main() {}")
        self.accept(["crates/core"])
        outside = Path(self.temporary.name).parent / (self.root.name + "-outside")
        outside.mkdir()
        self.addCleanup(lambda: outside.rmdir())
        target = outside / "input.txt"
        target.write_text("outside input")
        self.addCleanup(lambda: target.unlink())
        for name, destination, directory in (
            ("alias.txt", target, False),
            ("alias", outside, True),
        ):
            link = self.root / "crates/core" / name
            try:
                link.symlink_to(destination, target_is_directory=directory)
            except OSError as error:
                if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                    self.skipTest("Windows symlink privilege unavailable")
                raise
            with self.subTest(path=name), self.assertRaisesRegex(ValueError, "symlink"):
                self.verify_without_tools()
            link.unlink()

    def test_receipt_without_directory_inventory_requires_rebuild(self):
        receipt = self.accept([])
        for field in ("buildScriptInputRoots", "buildScriptInputDirectories"):
            incomplete = dict(receipt)
            incomplete.pop(field)
            self.builder.receipt.write_text(json.dumps(incomplete))
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "inventory"):
                self.verify_without_tools()
        receipt["schema"] = 2
        self.builder.receipt.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "contract changed"):
            self.verify_without_tools()

    def test_build_configuration_is_derived_from_cargo_and_module_map(self):
        self.assertEqual(self.builder.configuration["library"], "fixture")
        self.assertEqual(self.builder.configuration["module"], "CFixture")
        self.assertEqual(self.builder.configuration["bundleIdentifier"], "org.example.fixture")

    def test_sdk_bundle_identifier_must_match_even_when_output_hashes_match(self):
        receipt = self.accept([])
        self.verify_without_tools()
        (
            self.builder.artifact / "macos-arm64_x86_64/CFixture.framework/Resources/Info.plist"
        ).write_bytes(
            plistlib.dumps({"MinimumOSVersion": "26.0", "CFBundleIdentifier": "org.example.other"})
        )
        receipt["outputs"] = hashes(files(self.builder.artifact), self.root)
        self.builder.receipt.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "metadata differs from the SDK bundle identifier"):
            self.verify_without_tools()

    def test_recorded_abi_must_match_the_exported_header_contract(self):
        receipt = self.accept([])
        receipt["abiVersion"] = 2
        self.builder.receipt.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "ABI receipt"):
            self.verify_without_tools()

    def test_captured_inventory_must_match_before_native_verification(self):
        receipt = self.accept([])
        capture_outputs = Mock(return_value=receipt["outputs"])
        with (
            patch.object(macos_framework, "framework_inventory") as inventory,
            patch.object(self.builder, "_verify_framework") as verify_native,
        ):
            self.builder._verify_receipt(receipt, capture_outputs=capture_outputs)
            capture_outputs.assert_called_once_with()
            verify_native.assert_called_once()

            capture_outputs.reset_mock(return_value=True)
            library = self.builder.artifact / "macos-arm64_x86_64/CFixture.framework/CFixture"
            name = library.relative_to(self.root).as_posix()
            capture_outputs.return_value = receipt["outputs"] | {name: "changed digest"}
            verify_native.reset_mock()
            with self.assertRaisesRegex(ValueError, "Native artifact differs from its receipt"):
                self.builder._verify_receipt(receipt, capture_outputs=capture_outputs)
            capture_outputs.assert_called_once_with()
            verify_native.assert_not_called()
        inventory.assert_not_called()

    def test_standalone_verification_rejects_changed_framework_bytes_before_native_checks(self):
        self.accept([])
        library = self.builder.artifact / "macos-arm64_x86_64/CFixture.framework/CFixture"
        library.write_bytes(b"changed framework binary")
        with (
            patch.object(self.builder, "_verify_framework") as verify_native,
            self.assertRaisesRegex(ValueError, "Native artifact differs from its receipt"),
        ):
            self.builder.verify()
        verify_native.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Requires Unix file modes")
    def test_receipt_verification_checks_permissions_even_when_output_hashes_match(self):
        receipt = self.accept([])
        library = self.builder.artifact / "macos-arm64_x86_64/CFixture.framework/CFixture"
        library.chmod(0o4755)
        name = library.relative_to(self.root).as_posix()
        self.assertEqual(self.builder._installed_product()[1][name], receipt["outputs"][name])
        with self.assertRaisesRegex(ValueError, "Unexpected framework permissions"):
            self.verify_without_tools()

    def test_windows_abi_checks_the_optional_extension_with_the_portable_version(self):
        self.write("crates/ffi/cbindgen-windows.toml", 'language = "C"\n')
        self.write(
            "crates/ffi/include/windows/fixture_windows.h",
            "#define FIXTURE_WINDOWS_ABI_VERSION 3U\nuint32_t fixture_windows_abi_version(void);\n",
        )
        self.write("crates/ffi/include/windows/old.h", "void fixture_old(void);\n")
        product = ffi.FfiProduct(self.root, symbol_prefix="fixture_")
        output = self.root / "probe.exe"
        versions = {"fixture_abi_version": 1, "fixture_windows_abi_version": 3}
        with patch.object(ffi, "compile_c"):
            product.compile_abi_probe(
                output,
                compiler=["cl.exe"],
                libraries=[],
                env={},
                abi_versions=versions,
                windows=True,
            )
        probe = output.with_suffix(".c").read_text()
        self.assertEqual(
            probe.splitlines()[2:5],
            ['#include "fixture.h"', '#include "windows/fixture_windows.h"', ""],
        )
        for getter, version in versions.items():
            with self.subTest(getter=getter):
                self.assertIn(f"_Static_assert({getter.upper()} == {version}u", probe)
                self.assertIn(f"= &{getter};", probe)
                self.assertIn(f"expected {version}, found ", probe)

    def test_verification_binds_the_abi_probe_to_the_receipted_binary(self):
        receipt = self.accept([])
        framework = self.builder.artifact / "macos-arm64_x86_64/CFixture.framework"
        library = framework / "CFixture"
        binary = framework / "Versions/A/CFixture"
        binary.parent.mkdir(parents=True, exist_ok=True)
        library.replace(binary)
        symlink_or_skip(self, library, binary.relative_to(framework))
        receipt["outputs"] = hashes(files(self.builder.artifact), self.root)
        self.builder.receipt.write_text(json.dumps(receipt))

        inspect = self.framework_inspection()
        with (
            patch.object(xcframework, "framework_inspector", return_value=nullcontext(inspect)),
            patch.object(self.builder, "compile_abi_probe"),
            patch.object(self.builder, "run_abi_probe"),
            patch.object(xcframework, "abi_probe_architecture", return_value="arm64"),
            patch.object(subprocess, "run"),
            patch.object(xcframework, "file_sha256", wraps=xcframework.file_sha256) as digest,
        ):
            self.builder.verify()
            digest.assert_called_once_with(library)

            # Mach-O inspection is between the receipt comparison and the ABI probe.
            def change_binary(*args, **kwargs):
                binary.write_bytes(b"changed binary")
                return ["_fixture_abi_version"], 1

            inspect.inspect_c_header.side_effect = change_binary
            with self.assertRaisesRegex(ValueError, "changed during the ABI probe"):
                self.builder.verify()

    @unittest.skipUnless(sys.platform == "darwin", "Requires native Clang and a dylib loader")
    def test_native_abi_probe_rejects_the_wrong_runtime_version(self):
        library = self.root / "CFixture.framework/CFixture"
        library.parent.mkdir()
        source = self.write(
            "fixture.c", "#include <stdint.h>\nuint32_t fixture_abi_version(void) { return 1; }\n"
        )
        subprocess.run(
            [
                "xcrun",
                "clang",
                "-dynamiclib",
                "-install_name",
                "@rpath/CFixture.framework/CFixture",
                str(source),
                "-o",
                str(library),
            ],
            check=True,
        )
        self.builder.probe_abi(library, os.environ, abi_version=1)
        self.write(
            "crates/ffi/include/fixture.h",
            "#include <stdint.h>\n#define FIXTURE_ABI_VERSION 2U\nuint32_t fixture_abi_version(void);\n",
        )
        with self.assertRaisesRegex(ValueError, "Native ABI runtime probe failed"):
            self.builder.probe_abi(library, os.environ, abi_version=2)

    def test_macos_contract_uses_module_headers_without_windows_only_apis(self):
        before = self.builder.inputs()
        header = self.write(
            "crates/ffi/include/windows/fixture.h", "void fixture_windows_start(void);\n"
        )
        self.assertEqual(self.builder.headers, [self.root / "crates/ffi/include/fixture.h"])
        self.assertEqual(self.builder.inputs(), before)
        self.assertIn(header.relative_to(self.root).as_posix(), self.builder.build_sources())

    def test_module_map_cannot_read_a_header_outside_the_include_directory(self):
        self.write(
            "crates/ffi/module.modulemap", 'framework module CFixture { header "../Cargo.toml" }'
        )
        with self.assertRaisesRegex(ValueError, "generated XCFramework module map differs"):
            _ = self.builder.headers

    def test_verification_rejects_changed_production_before_native_effects(self):
        self.accept([])
        self.write("crates/core/src/lib.rs", "pub fn changed_runtime() {}")
        with (
            patch.object(subprocess, "run") as run,
            self.assertRaisesRegex(ValueError, "Production source"),
        ):
            self.builder.verify()
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
