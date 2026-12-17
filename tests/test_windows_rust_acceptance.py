import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from sdk_tooling import windows_rust_acceptance as driver
from sdk_tooling.adapters import support_inputs

COMMIT = "a" * 40
FINGERPRINT = "b" * 64
TARGET = "x86_64-pc-windows-msvc"
CONTROLLER = "controller.exe"
CHILD = "owned-window.exe"
REPORT = b'{"status":"passed","steps":["geometry","lifecycle"]}'


class WindowsRustAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.environment = {
            "GITHUB_SHA": COMMIT,
            "GITHUB_RUN_ID": "42",
            "GITHUB_RUN_ATTEMPT": "2",
            "VM_RUNNER_SOURCE_COMMIT": COMMIT,
            "VM_RUNNER_SOURCE_FINGERPRINT": FINGERPRINT,
            "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUNNER": "wrong runner",
        }
        self.enterContext(patch.object(driver.windows, "host_architecture", return_value="arm64"))
        self.select_environment = self.enterContext(
            patch.object(
                driver.windows,
                "native_msvc_environment",
                side_effect=lambda _, values, **options: (
                    dict(values, PATH="selected MSVC environment"),
                    self.root,
                ),
            )
        )
        self.support = self.enterContext(
            patch.object(driver, "support_inputs", return_value={"fixture": "c" * 64})
        )

    def test_fixture_executable_and_inventory_bind_x64_build_output(self):
        executable = self.root / "fixture.exe"
        header = b"MZ" + bytes(58) + struct.pack("<I", 64) + b"PE\0\0"
        executable.write_bytes(header + struct.pack("<H", 0x8664))
        self.assertEqual(driver.fixture_executable(self.root, executable.name), executable)
        inventory = driver.FixtureInventory(self.root, iter((executable,)))
        self.assertEqual(
            inventory.hashes, {executable.name: driver.artifacts.file_sha256(executable)}
        )
        inventory.verify_unchanged("Fixture changed")

        executable.write_bytes(header + struct.pack("<H", 0xAA64))
        with self.assertRaisesRegex(ValueError, "Fixture changed"):
            inventory.verify_unchanged("Fixture changed")
        with self.assertRaisesRegex(ValueError, "Expected target-native x64"):
            driver.fixture_executable(self.root, executable.name)
        with self.assertRaisesRegex(ValueError, "Expected an ordinary file"):
            driver.fixture_executable(self.root, "../fixture.exe")

    def test_detached_cargo_commands_and_windows_x64_receipt(self):
        self.environment["RUNNER_TEMP"] = str(self.root)
        staged = self.root / "staged"
        manifest = staged / "fixture/Cargo.toml"
        build = self.root / "build"
        acceptance = driver.RustAcceptance(self.root, self.environment, disable_incremental=True)
        self.select_environment.assert_called_once_with(
            "arm64", self.environment, target_architecture="x64"
        )
        expected_env = self.environment | {
            "PATH": "selected MSVC environment",
            "RUSTUP_AUTO_INSTALL": "0",
            "CARGO_INCREMENTAL": "0",
        }
        del expected_env["CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUNNER"]
        with patch.object(driver.subprocess, "run") as run:
            acceptance.fetch(cwd=staged)
            acceptance.check("--workspace", cwd=staged)
            acceptance.fetch("--manifest-path", manifest, cwd=staged)
            acceptance.build("--manifest-path", manifest, "--release", target_dir=build, cwd=staged)
            acceptance.run("fixture.exe", "target.exe")
        options = ("--workspace", "--target", TARGET, "--locked", "--offline")
        self.assertEqual(
            run.call_args_list,
            [
                call(
                    ("cargo", "fetch", "--locked", "--target", TARGET),
                    cwd=staged,
                    env=expected_env,
                    check=True,
                ),
                call(
                    ("cargo", "clippy", *options, "--all-targets", "--", "-D", "warnings"),
                    cwd=staged,
                    env=expected_env,
                    check=True,
                ),
                call(("cargo", "test", *options), cwd=staged, env=expected_env, check=True),
                call(
                    ("cargo", "fetch", "--locked", "--target", TARGET, "--manifest-path", manifest),
                    cwd=staged,
                    env=expected_env,
                    check=True,
                ),
                call(
                    (
                        "cargo",
                        "build",
                        "--manifest-path",
                        manifest,
                        "--release",
                        "--target",
                        TARGET,
                        "--target-dir",
                        build,
                        "--locked",
                        "--offline",
                    ),
                    cwd=staged,
                    env=expected_env,
                    check=True,
                ),
                call(("fixture.exe", "target.exe"), cwd=self.root, env=expected_env, check=True),
            ],
        )
        with patch.object(driver.platform, "platform", return_value="Windows-fixture"):
            output = acceptance.output("test-")
            receipt = output / "test.json"
            acceptance.verify_source("Sources changed")
            acceptance.write_receipt(receipt, {"fixture": "passed"})
        self.assertEqual(output.parent, self.root / "sdk-acceptance")
        self.assertEqual(
            json.loads(receipt.read_bytes()),
            {
                "source": COMMIT,
                "workspaceFingerprint": FINGERPRINT,
                "target": TARGET,
                "runtime": "win-x64",
                "hostArchitecture": "arm64",
                "supportInputs": {"fixture": "c" * 64},
                "os": "Windows-fixture",
                "run": "42",
                "attempt": "2",
                "fixture": "passed",
            },
        )
        with self.assertRaisesRegex(ValueError, "distinct extra receipt fields"):
            acceptance.write_receipt(receipt, {"source": "different source"})
        self.assertEqual(json.loads(receipt.read_bytes())["source"], COMMIT)

    def test_rechecks_original_source_and_support_independent_of_child_env(self):
        acceptance = driver.RustAcceptance(self.root, self.environment)
        self.assertNotIn("CARGO_INCREMENTAL", acceptance.env)
        acceptance.env["VM_RUNNER_SOURCE_FINGERPRINT"] = "d" * 64
        acceptance.verify_source("Inputs changed")
        self.environment["VM_RUNNER_SOURCE_FINGERPRINT"] = "e" * 64
        with self.assertRaisesRegex(ValueError, "Inputs changed"):
            acceptance.verify_source("Inputs changed")
        self.environment["VM_RUNNER_SOURCE_FINGERPRINT"] = FINGERPRINT
        self.support.return_value = {"fixture": "f" * 64}
        with self.assertRaisesRegex(ValueError, "Inputs changed"):
            acceptance.verify_source("Inputs changed")

    @unittest.skipIf(os.name == "nt", "creating symlinks on Windows can require privileges")
    def test_rejects_output_parent_replaced_with_symlink_after_preparation(self):
        acceptance = driver.RustAcceptance(self.root, self.environment)
        outside = self.root / "other"
        outside.mkdir()
        (self.root / ".native-build").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "requires its own directory"):
            acceptance.output("test-")
        self.assertEqual(list(outside.iterdir()), [])

    def declare(self, *, report=False):
        self.support.side_effect = support_inputs
        (self.root / "sdk-tooling.toml").write_text(
            f"""
            [checks.windows_rust]
            name = "fixture-windows"
            check = ["-p", "fixture"]
            build = ["-p", "fixture", "--examples"]
            controller = "debug/examples/{CONTROLLER}"
            target = "debug/examples/{CHILD}"
            """
            + (
                "desktop_report = true\n"
                if report
                else """
                disable_incremental = true
                input_packages = ["crates/fixture"]
                acceptance = ["owned lifecycle"]
                """
            ),
            encoding="utf-8",
        )
        for path in (
            "Cargo.toml",
            "Cargo.lock",
            "rust-toolchain.toml",
            "crates/fixture/Cargo.toml",
        ):
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()
        source = self.root / "crates/fixture/src/lib.rs"
        source.parent.mkdir(exist_ok=True)
        source.write_text("// owned fixture\n", encoding="utf-8")
        return source

    def simulate_fixture(self, *, before_run=None, after_run=None, report=REPORT):
        commands = []

        def run(command, *, cwd, env, check):
            self.assertEqual(cwd, self.root)
            self.assertTrue(check)
            self.assertNotIn("CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUNNER", env)
            commands.append(command)
            if command[:2] == ("cargo", "build"):
                build = command[command.index("--target-dir") + 1] / TARGET / "debug/examples"
                build.mkdir(parents=True)
                header = b"MZ" + bytes(58) + struct.pack("<I", 64) + b"PE\0\0\x64\x86"
                for name in (CONTROLLER, CHILD):
                    (build / name).write_bytes(header)
                if before_run:
                    before_run()
            elif command[0] != "cargo":
                controller, child, *evidence = command
                self.assertEqual((controller.name, child.name), (CONTROLLER, CHILD))
                if evidence and report is not None:
                    (output,) = evidence
                    output.mkdir()
                    (output / "result.json").write_bytes(report)
                if after_run:
                    after_run(child)

        self.enterContext(patch.object(driver.subprocess, "run", side_effect=run))
        self.enterContext(patch("builtins.print"))
        return commands

    def test_manifest_runs_owned_lifecycle_and_records_rust_inputs(self):
        source = self.declare()
        commands = self.simulate_fixture()
        with self.assertRaisesRegex(ValueError, "--desktop requires"):
            driver.accept_manifest(self.root, self.environment, desktop=True)
        receipt = driver.accept_manifest(self.root, self.environment)
        self.assertEqual(
            [command[1] for command in commands[:4]], ["fetch", "clippy", "test", "build"]
        )
        self.assertEqual(commands[1][2:4], ("-p", "fixture"))
        self.assertEqual(commands[3][2:5], ("-p", "fixture", "--examples"))
        controller, target = commands[4]
        self.assertFalse(controller.exists())
        self.assertFalse(target.exists())
        evidence = json.loads(receipt.read_bytes())
        self.assertEqual(evidence["source"], COMMIT)
        self.assertEqual(evidence["acceptance"], ["owned lifecycle"])
        self.assertEqual(
            evidence["supportInputs"]["sdk-tooling.toml"],
            driver.artifacts.file_sha256(self.root / "sdk-tooling.toml"),
        )
        self.assertEqual(set(evidence["desktopExecutables"]), {CONTROLLER, CHILD})
        self.assertEqual(
            evidence["rustInputs"]["crates/fixture/src/lib.rs"],
            driver.artifacts.file_sha256(source),
        )

    def test_manifest_skips_or_records_the_optional_desktop_report(self):
        self.declare(report=True)
        commands = self.simulate_fixture()
        skipped = driver.accept_manifest(self.root, self.environment)
        self.assertEqual(len(commands), 4)
        self.assertIsNone(json.loads(skipped.read_bytes())["desktopFixture"])
        receipt = driver.accept_manifest(self.root, self.environment, desktop=True)
        self.assertEqual(len(commands), 9)
        self.assertEqual(receipt.name, "fixture-windows.json")
        report = receipt.parent / "desktop" / "result.json"
        self.assertEqual(commands[-1][-1], report.parent)
        self.assertEqual(report.read_bytes(), REPORT)
        self.assertEqual(
            json.loads(receipt.read_bytes())["desktopFixture"],
            {"result": json.loads(REPORT), "sha256": driver.artifacts.file_sha256(report)},
        )

    def test_manifest_rejects_a_failed_desktop_report(self):
        self.declare(report=True)
        self.simulate_fixture(report=b'{"status":"failed"}')
        with self.assertRaisesRegex(ValueError, "Owned window acceptance did not pass"):
            driver.accept_manifest(self.root, self.environment, desktop=True)
        self.assertEqual(list(self.root.rglob("fixture-windows.json")), [])

    def test_manifest_rechecks_inputs_before_running_the_fixture(self):
        source = self.declare()
        commands = self.simulate_fixture(
            before_run=lambda: source.write_text("// changed\n", encoding="utf-8")
        )
        with self.assertRaisesRegex(ValueError, "sources or tools changed"):
            driver.accept_manifest(self.root, self.environment)
        self.assertEqual(len(commands), 4)
        self.assertEqual(list(self.root.rglob("fixture-windows.json")), [])

    def test_manifest_rejects_settings_that_differ_from_the_initial_support_inputs(self):
        self.declare()
        manifest = self.root / "sdk-tooling.toml"
        commands = self.simulate_fixture()

        def capture_changed_manifest(root):
            manifest.write_bytes(manifest.read_bytes() + b"\n# settings changed\n")
            return support_inputs(root)

        self.support.side_effect = capture_changed_manifest
        with self.assertRaisesRegex(ValueError, "sources or tools changed"):
            driver.accept_manifest(self.root, self.environment)
        self.assertEqual(commands, [])
        self.assertEqual(list(self.root.rglob("fixture-windows.json")), [])

    def test_manifest_rejects_changed_settings_before_running_the_fixture(self):
        self.declare()
        manifest = self.root / "sdk-tooling.toml"
        commands = self.simulate_fixture(
            before_run=lambda: manifest.write_bytes(manifest.read_bytes() + b"\n# changed\n")
        )
        with self.assertRaisesRegex(ValueError, "sources or tools changed"):
            driver.accept_manifest(self.root, self.environment)
        self.assertEqual(len(commands), 4)
        self.assertEqual(list(self.root.rglob("fixture-windows.json")), [])

    def test_manifest_rechecks_executables_after_running_the_fixture(self):
        self.declare()
        self.simulate_fixture(after_run=lambda child: child.write_bytes(b"replaced"))
        with self.assertRaisesRegex(ValueError, "fixture executables changed"):
            driver.accept_manifest(self.root, self.environment)
        self.assertEqual(list(self.root.rglob("fixture-windows.json")), [])
