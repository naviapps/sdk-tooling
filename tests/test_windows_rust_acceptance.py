import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from sdk_tooling import cargo_tools
from sdk_tooling import windows_rust_acceptance as driver
from sdk_tooling.__main__ import main
from sdk_tooling.adapters import support_inputs
from tests.git_fixtures import fixture_git

COMMIT = "a" * 40
FINGERPRINT = "b" * 64
TARGET = "x86_64-pc-windows-msvc"
CONTROLLER = "controller.exe"
CHILD = "owned-window.exe"
SINGLE = "package_identity.exe"
INPUT_PROBE = "release/examples/input_probe.exe"
OVERLAY_PROBE = "release/examples/desktop_overlay_probe.exe"
X64_PE = b"MZ" + bytes(58) + struct.pack("<I", 64) + b"PE\0\0\x64\x86"
REPORT = b'{"status":"passed","steps":["geometry","lifecycle"]}'


def setUpModule():
    root = cargo_tools.source_root()
    global native_validator
    native_validator = cargo_tools.build_executable(
        root,
        "cargo-registry",
        "sdk-cargo-registry",
        env=os.environ,
        target=None,
        target_dir=root / "target",
    )


class WindowsRustAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.object(driver.cargo_tools, "build_executable", return_value=native_validator)
        )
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
            self.assertTrue(check)
            self.assertNotIn("CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUNNER", env)
            if command[0] == "cargo" or len(command) == 2:
                self.assertEqual(cwd, self.root)
                self.assertEqual(
                    env.get("VM_RUNNER_ARTIFACTS_DIR"),
                    self.environment.get("VM_RUNNER_ARTIFACTS_DIR"),
                )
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
                    self.assertEqual(cwd, controller.parent)
                    self.assertEqual(env["VM_RUNNER_ARTIFACTS_DIR"], str(output.parent))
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
        self.environment["GITHUB_ACTIONS"] = "true"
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

    def test_manifest_rejects_an_opted_out_hosted_desktop_before_host_setup(self):
        self.declare(report=True)
        with (self.root / "sdk-tooling.toml").open("a", encoding="utf-8") as manifest:
            manifest.write("allow_hosted_desktop = false\n")
        self.environment["GITHUB_ACTIONS"] = "true"
        with self.assertRaisesRegex(ValueError, "requires? an owned interactive Windows desktop"):
            driver.accept_manifest(self.root, self.environment, desktop=True)
        self.select_environment.assert_not_called()
        self.support.assert_not_called()

    def test_detached_build_binds_workspace_pins_and_rejects_source_drift(self):
        self.declare(report=True)
        manifest = self.root / "sdk-tooling.toml"
        manifest.write_text(
            manifest.read_text()
            + 'detached_source = true\ngit_dependencies = ["sdk", "sdk-windows"]\n',
            encoding="utf-8",
        )
        dependencies = ("sdk", "sdk-windows")
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        unrelated = checkout / "unrelated"
        unrelated.mkdir()
        for root in (checkout, unrelated):
            fixture_git(root, "init", "--object-format=sha1")
            for package in dependencies:
                manifest_path = root / package / "Cargo.toml"
                manifest_path.parent.mkdir()
                manifest_path.write_text(f'[package]\nname = "{package}"\n', encoding="utf-8")
            fixture_git(root, "add", "--all")
            fixture_git(root, "commit", "-m", f"Dependency {root.name}")
        revision = fixture_git(checkout, "rev-parse", "HEAD")
        url = "https://example.invalid/sdk"
        source_id = f"git+{url}?rev={revision}#{revision}"
        (self.root / "Cargo.toml").write_text(
            "[workspace.dependencies]\n"
            + "".join(
                f'{name} = {{ git = "{url}", rev = "{revision}" }}\n' for name in dependencies
            ),
            encoding="utf-8",
        )
        (self.root / "Cargo.lock").write_text(
            "version = 4\n"
            + "".join(
                f'[[package]]\nname = "{name}"\nversion = "1.0.0"\nsource = "{source_id}"\n'
                for name in dependencies
            ),
            encoding="utf-8",
        )
        (self.root / ".gitignore").write_text("/local-only\n", encoding="utf-8")
        fixture_git(self.root, "init", "--object-format=sha256")
        fixture_git(self.root, "add", "--all")
        fixture_git(self.root, "commit", "-m", "SDK source")
        commit = fixture_git(self.root, "rev-parse", "HEAD")
        (self.root / "local-only").touch()
        evidence = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cargo_source = evidence / "metadata.rs"
        cargo = evidence / "fixture-cargo.exe"
        metadata_file = evidence / "metadata.json"
        metadata_cwd = evidence / "metadata.cwd"
        cargo_source.write_text(
            """
use std::{env, fs, io::{self, Write}};

fn main() {
    assert_eq!(env::args().skip(1).collect::<Vec<_>>(), [
        "metadata", "--locked", "--offline", "--format-version", "1",
        "--filter-platform", "x86_64-pc-windows-msvc",
    ]);
    assert_eq!(env::var("PATH").unwrap(), "selected MSVC environment");
    assert_eq!(env::var("RUSTUP_AUTO_INSTALL").unwrap(), "0");
    assert_eq!(env::var("CARGO_NET_OFFLINE").unwrap(), "true");
    assert_eq!(env::var("GIT_CONFIG_GLOBAL").unwrap(), if cfg!(windows) { "nul" } else { "/dev/null" });
    assert!(env::var_os("GIT_DIR").is_none());
    assert!(env::var_os("GH_TOKEN").is_none());
    let metadata = std::path::PathBuf::from(env::var_os("METADATA_FILE").unwrap());
    fs::write(metadata.with_extension("cwd"), env::current_dir().unwrap().to_str().unwrap()).unwrap();
    let bytes = fs::read(metadata).unwrap();
    if bytes == b"cargo failure" {
        eprintln!("fixture-private-stderr");
        std::process::exit(17);
    }
    io::stdout().write_all(&bytes).unwrap();
}
""",
            encoding="utf-8",
        )
        subprocess.run(["rustc", cargo_source, "-o", cargo], check=True)
        environment = {
            "GITHUB_SHA": commit,
            "GIT_CONFIG_GLOBAL": str(evidence / "gitconfig"),
            "GIT_DIR": str(evidence / "unrelated"),
            "GH_TOKEN": "test-token",
            "METADATA_FILE": str(metadata_file),
            "VM_RUNNER_ARTIFACTS_DIR": str(evidence),
        }
        git = Path(shutil.which("git")).resolve(strict=True)
        real_run = subprocess.run
        fixture_bytes = {name: X64_PE + name.encode() for name in (CONTROLLER, CHILD)}

        failures = {
            "invalid metadata": "Invalid Cargo metadata",
            "wrong workspace": "Cargo resolved a different workspace root",
            "pin mismatch": "Cargo metadata must select one immutable sdk dependency",
            "lock mismatch": "no exact Cargo.lock identity",
            "wrong checkout": "Cargo checkout for sdk differs",
        }
        for failure in (None, *failures, "cargo failure", "changed source"):
            with self.subTest(failure=failure):
                actions = []
                tree = None
                metadata_cwd.unlink(missing_ok=True)

                def write_metadata(cwd):
                    if failure in ("invalid metadata", "cargo failure"):
                        metadata_file.write_text(failure, encoding="utf-8")
                        return
                    sources = unrelated if failure == "wrong checkout" else checkout
                    metadata_file.write_text(
                        json.dumps(
                            {
                                "workspace_root": str(
                                    evidence if failure == "wrong workspace" else cwd
                                ),
                                "packages": [
                                    {
                                        "name": name,
                                        "version": "2.0.0"
                                        if failure == "lock mismatch"
                                        else "1.0.0",
                                        "source": source_id.replace("?rev=", "?branch=")
                                        if failure == "pin mismatch"
                                        else source_id,
                                        "manifest_path": str(sources / name / "Cargo.toml"),
                                    }
                                    for name in dependencies
                                ],
                            }
                        ),
                        encoding="utf-8",
                    )

                def run(command, *, cwd, env, check, **options):
                    nonlocal tree
                    if command[0] == "git":
                        self.assertNotIn("GIT_DIR", env)
                        self.assertNotIn("Git_Work_Tree", env)
                        return real_run(command, cwd=cwd, env=env, check=check, **options)
                    if command[0] == "cargo":
                        tree = cwd
                        self.assertNotEqual(cwd, self.root)
                        self.assertFalse((cwd / "local-only").exists())
                        self.assertEqual(env["GIT_CONFIG_GLOBAL"], environment["GIT_CONFIG_GLOBAL"])
                        if command[1] == "fetch":
                            self.assertFalse(metadata_cwd.exists())
                            write_metadata(cwd)
                        else:
                            self.assertEqual(
                                Path(metadata_cwd.read_text(encoding="utf-8")).resolve(), cwd
                            )
                        actions.append(command[1])
                    if command[:2] == ("cargo", "build"):
                        build = (
                            command[command.index("--target-dir") + 1] / TARGET / "debug/examples"
                        )
                        build.mkdir(parents=True)
                        for name, data in fixture_bytes.items():
                            (build / name).write_bytes(data)
                        (build / "other.dll").touch()
                        if failure == "changed source":
                            (cwd / "Cargo.toml").write_text("# changed\n", encoding="utf-8")
                    if command[0] != "cargo":
                        controller, child, report = command
                        actions.append("desktop")
                        self.assertEqual(cwd, controller.parent)
                        self.assertEqual(child.parent, controller.parent)
                        self.assertCountEqual(
                            [path.name for path in cwd.iterdir()], [CONTROLLER, CHILD]
                        )
                        self.assertEqual(env["VM_RUNNER_ARTIFACTS_DIR"], str(report.parent))
                        report.mkdir()
                        (report / "result.json").write_bytes(REPORT)

                previous_receipts = set(evidence.rglob("fixture-windows.json"))
                with (
                    patch.object(driver.subprocess, "run", side_effect=run),
                    patch.object(driver.platform, "platform", return_value="Windows-fixture"),
                    patch(
                        "sdk_tooling.registry_sources.shutil.which", return_value=str(cargo)
                    ) as find_cargo,
                    patch.object(driver, "first_developer_file", return_value=git) as find_git,
                    patch.object(driver.subprocess, "Popen", wraps=subprocess.Popen) as spawn,
                    patch.dict(
                        os.environ, {"GIT_DIR": "/elsewhere", "Git_Work_Tree": "/elsewhere"}
                    ),
                ):
                    expected = ["fetch"]
                    if failure in failures:
                        with self.assertRaisesRegex(ValueError, failures[failure]):
                            driver.accept_manifest(self.root, environment, desktop=True)
                    elif failure == "cargo failure":
                        with self.assertRaises(RuntimeError) as error:
                            driver.accept_manifest(self.root, environment, desktop=True)
                        self.assertEqual(
                            str(error.exception),
                            "Offline Cargo dependency inspection failed (Cargo metadata): exited with status 17",
                        )
                    else:
                        expected.extend(("clippy", "test", "build"))
                        if failure:
                            with self.assertRaisesRegex(
                                ValueError, "differs from its accepted revision"
                            ):
                                driver.accept_manifest(self.root, environment, desktop=True)
                        else:
                            receipt = driver.accept_manifest(self.root, environment, desktop=True)
                            data = json.loads(receipt.read_bytes())
                            self.assertEqual(data["source"], commit)
                            self.assertEqual(
                                data["gitSources"], {"sdk": revision, "sdk-windows": revision}
                            )
                            self.assertEqual(
                                data["desktopExecutables"],
                                {
                                    name: hashlib.sha256(data).hexdigest()
                                    for name, data in fixture_bytes.items()
                                },
                            )
                            expected.append("desktop")
                find_git.assert_called_once_with("selected MSVC environment", "git.exe")
                find_cargo.assert_called_once_with(
                    "cargo", path=str(tree / "selected MSVC environment")
                )
                self.assertEqual(Path(metadata_cwd.read_text(encoding="utf-8")).resolve(), tree)
                self.assertEqual(
                    [
                        args[0][1]
                        for args, _ in spawn.call_args_list
                        if Path(args[0][0]).stem == "sdk-cargo-registry"
                    ],
                    ["windows-rust"],
                )
                self.assertEqual(actions, expected)
                self.assertFalse(tree.parent.exists())
                if failure:
                    self.assertEqual(set(evidence.rglob("fixture-windows.json")), previous_receipts)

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

    def declare_probe_workspace(self, *, rust_consumer=True):
        self.support.side_effect = support_inputs
        (self.root / "sdk-tooling.toml").write_text(
            f"""
            [checks.rust_c]
            git_url = "https://github.com/example/fixture"
            rust_packages = ["fixture"]

            [checks.windows_rust]
            name = "fixture-windows"
            check = ["--workspace"]
            build = ["--release", "--example", "input_probe", "--example", "desktop_overlay_probe"]
            desktop_probes = {{ "{INPUT_PROBE}" = [], "{OVERLAY_PROBE}" = ["--owned-desktop"] }}
            input_packages = ["crates"]
            rust_consumer = {str(rust_consumer).lower()}
            """,
            encoding="utf-8",
        )
        for relative in (
            "Cargo.toml",
            "Cargo.lock",
            "rust-toolchain.toml",
            "crates/fixture/Cargo.toml",
            "crates/fixture/src/lib.rs",
            "crates/fixture/examples/input_probe.rs",
            "crates/fixture/examples/data/expected.json",
            "crates/fixture/target/debug/cache.bin",
        ):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(relative.encode())

    def simulate_probes(self, *, after_build=None, after_probe=None, bad_abi=False):
        commands = []
        binaries = {INPUT_PROBE: X64_PE + b"input", OVERLAY_PROBE: X64_PE + b"overlay"}
        if bad_abi:
            binaries[OVERLAY_PROBE] = X64_PE[:-2] + struct.pack("<H", 0xAA64)

        def run(command, *, cwd, env, check):
            self.assertTrue(check)
            commands.append(command)
            if command[0] == "cargo":
                self.assertEqual(cwd, self.root)
                self.assertNotIn("CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUNNER", env)
                if command[1] == "build":
                    build = Path(command[command.index("--target-dir") + 1]) / TARGET
                    for relative, data in binaries.items():
                        path = build / relative
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(data)
                    if after_build:
                        after_build()
            else:
                executable = Path(command[0])
                (expected,) = (
                    data
                    for relative, data in binaries.items()
                    if Path(relative).name == executable.name
                )
                self.assertEqual(executable.read_bytes(), expected)
                if after_probe:
                    after_probe(executable)

        self.enterContext(patch.object(driver.subprocess, "run", side_effect=run))
        self.enterContext(patch("builtins.print"))
        return commands, binaries

    def test_headless_acceptance_runs_exact_x64_rust_consumer_and_retains_evidence(self):
        self.declare_probe_workspace()
        commands, _ = self.simulate_probes()
        consumer = driver.sdk_checks.rust_c
        tree = "d" * 40
        lock = b"consumer lockfile"
        metadata = {"packages": [{"name": "fixture"}]}
        git_identity = f"git+https://github.com/example/fixture?rev={COMMIT}#{COMMIT}"

        def run_consumer(
            root, work, url, packages, revision, sdk_tree, delivery, resolved, **options
        ):
            self.assertEqual([command[1] for command in commands], ["fetch", "clippy", "test"])
            self.assertEqual((root, delivery), (self.root, self.root))
            self.assertFalse(work.is_relative_to(root))
            self.assertEqual((url, packages), ("https://github.com/example/fixture", ("fixture",)))
            self.assertEqual((revision, sdk_tree), (COMMIT, tree))
            self.assertEqual(options["windows_architecture"], "x64")
            self.assertEqual(options["_msvc_environment"]["PATH"], "selected MSVC environment")
            self.assertEqual(options["_registry_executable"].stem, "sdk-cargo-registry")
            resolved(tree, git_identity, lock, json.dumps(metadata), 1, windows_host="arm64")
            return "consumer passed\n"

        with (
            patch.object(sys, "platform", "win32"),
            patch.object(consumer, "_source_revision", return_value=(COMMIT, tree)) as source,
            patch.object(consumer, "_clean_revision") as clean,
            patch.object(consumer.rust_git, "_run_rust", side_effect=run_consumer) as rust,
        ):
            receipt = driver.accept_manifest(self.root, self.environment)
        self.select_environment.assert_called_once_with(
            "arm64", self.environment, target_architecture="x64"
        )
        source.assert_called_once_with(self.root, COMMIT)
        clean.assert_called_once_with(self.root, COMMIT)
        rust.assert_called_once()
        self.assertFalse(rust.call_args.args[1].exists())
        self.assertEqual([command[1] for command in commands], ["fetch", "clippy", "test"])
        evidence = json.loads(receipt.read_bytes())
        self.assertEqual(evidence["desktopProbes"], [])
        self.assertFalse(evidence.get("desktopExecutables"))
        files = {path.name: path.read_bytes() for path in receipt.parent.glob("rust-consumer.*")}
        self.assertEqual(
            evidence["rustConsumer"],
            {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
        )
        self.assertEqual(files.pop("rust-consumer.Cargo.lock"), lock)
        self.assertEqual(json.loads(files.pop("rust-consumer.cargo-metadata.json")), metadata)
        (report,) = files.values()
        self.assertEqual(
            json.loads(report),
            {
                "sdkRevision": COMMIT,
                "sdkTree": tree,
                "remoteAuthenticationTested": False,
                "nativeRebuilt": False,
                "state": "passed",
                "rust": {
                    "delivery": "complete-local-Git-mirror",
                    "mirrorTree": tree,
                    "gitIdentity": git_identity,
                    "cargoLockSHA256": hashlib.sha256(lock).hexdigest(),
                    "resolvedPackageCount": 1,
                    "host": "aarch64-pc-windows-msvc",
                    "target": TARGET,
                    "runtimeOutput": "consumer passed\n",
                    "execution": "emulated",
                },
            },
        )

    def test_workspace_only_checks_and_records_nested_inputs_without_probes(self):
        self.declare_probe_workspace()
        commands, _ = self.simulate_probes()
        receipt = driver.accept_manifest(self.root, self.environment, workspace_only=True)
        self.assertEqual([command[1] for command in commands], ["fetch", "clippy", "test"])
        evidence = json.loads(receipt.read_bytes())
        self.assertEqual(evidence["source"], COMMIT)
        self.assertEqual(evidence["workspaceFingerprint"], FINGERPRINT)
        self.assertEqual(evidence["desktopProbes"], [])
        self.assertFalse(evidence.get("desktopExecutables"))
        self.assertIsNone(evidence["rustConsumer"])
        for path in (
            "crates/fixture/examples/input_probe.rs",
            "crates/fixture/examples/data/expected.json",
        ):
            self.assertEqual(
                evidence["rustInputs"][path], hashlib.sha256(path.encode()).hexdigest()
            )
        self.assertNotIn("crates/fixture/target/debug/cache.bin", evidence["rustInputs"])

    def test_consumer_sidecar_changes_during_desktop_probes_prevent_publication(self):
        self.declare_probe_workspace()
        lock = None

        def run_consumer(*, root, argv, _msvc_environment, _registry_executable):
            nonlocal lock
            self.assertEqual(_registry_executable.stem, "sdk-cargo-registry")
            self.assertTrue(_registry_executable.is_file())
            report = Path(argv[argv.index("--evidence") + 1])
            report.parent.mkdir()
            report.write_text('{"state":"passed"}', encoding="utf-8")
            lock = report.with_suffix(".Cargo.lock")
            lock.write_bytes(b"accepted lock")

        def change_lock(_):
            lock.write_bytes(b"changed lock")

        commands, _ = self.simulate_probes(after_probe=change_lock)
        with (
            patch.object(driver.sdk_checks, "_check_rust_consumer", side_effect=run_consumer),
            self.assertRaisesRegex(ValueError, "consumer evidence changed during acceptance"),
        ):
            driver.accept_manifest(self.root, self.environment, desktop=True)
        self.assertEqual(len(commands), 6)
        self.assertEqual(list((self.root / ".native-build").rglob("*.json")), [])

    def test_workspace_only_requires_a_declared_consumer_and_vm_source(self):
        self.declare_probe_workspace(rust_consumer=False)
        with self.assertRaisesRegex(ValueError, "[Ww]orkspace-only"):
            driver.accept_manifest(self.root, self.environment, workspace_only=True)
        self.declare_probe_workspace()
        for override in (
            {"VM_RUNNER_SOURCE_COMMIT": "invalid"},
            {"VM_RUNNER_SOURCE_FINGERPRINT": "invalid"},
            {"VM_RUNNER_SOURCE_COMMIT": None},
            {"VM_RUNNER_SOURCE_FINGERPRINT": None},
            {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"},
        ):
            environment = {
                key: value for key, value in (self.environment | override).items() if value
            }
            with self.subTest(override=override), self.assertRaises(ValueError):
                driver.accept_manifest(self.root, environment, workspace_only=True)
        self.select_environment.assert_not_called()

    def test_owned_desktop_builds_both_probes_once_and_runs_them_in_declared_order(self):
        self.declare_probe_workspace()
        commands, binaries = self.simulate_probes()
        receipt = driver.accept_manifest(
            self.root, self.environment, desktop=True, workspace_only=True
        )
        self.assertEqual(
            [command[1] for command in commands[:4]], ["fetch", "clippy", "test", "build"]
        )
        self.assertEqual(
            commands[3][2:7],
            ("--release", "--example", "input_probe", "--example", "desktop_overlay_probe"),
        )
        self.assertEqual(
            [(Path(executable).name, arguments) for executable, *arguments in commands[4:]],
            [(Path(INPUT_PROBE).name, []), (Path(OVERLAY_PROBE).name, ["--owned-desktop"])],
        )
        evidence = json.loads(receipt.read_bytes())
        self.assertEqual(evidence["desktopProbes"], ["input_probe", "desktop_overlay_probe"])
        self.assertEqual(
            evidence["desktopExecutables"],
            {Path(path).name: hashlib.sha256(data).hexdigest() for path, data in binaries.items()},
        )

    def test_declared_probes_reject_github_actions_before_host_setup(self):
        self.declare_probe_workspace(rust_consumer=False)
        for runner in ("github-hosted", "self-hosted"):
            environment = self.environment | {
                "GITHUB_ACTIONS": "true",
                "RUNNER_ENVIRONMENT": runner,
            }
            with (
                self.subTest(runner=runner),
                self.assertRaisesRegex(ValueError, "owned interactive Windows desktop"),
            ):
                driver.accept_manifest(self.root, environment, desktop=True)
        self.select_environment.assert_not_called()

    def test_declared_probes_reject_other_pe_architectures_before_execution(self):
        self.declare_probe_workspace(rust_consumer=False)
        commands, _ = self.simulate_probes(bad_abi=True)
        with self.assertRaisesRegex(ValueError, "Expected target-native x64"):
            driver.accept_manifest(self.root, self.environment, desktop=True)
        self.assertEqual(len(commands), 4)
        self.assertEqual(list(self.root.rglob("fixture-windows.json")), [])

    def test_declared_probes_recheck_the_next_executable_before_launch(self):
        self.declare_probe_workspace(rust_consumer=False)
        commands, _ = self.simulate_probes(
            after_probe=lambda path: path.with_name(Path(OVERLAY_PROBE).name).write_bytes(X64_PE)
        )
        with self.assertRaisesRegex(ValueError, "fixture executables changed"):
            driver.accept_manifest(self.root, self.environment, desktop=True)
        self.assertEqual([command[0].name for command in commands[4:]], [Path(INPUT_PROBE).name])
        self.assertEqual(list(self.root.rglob("fixture-windows.json")), [])

    def test_declared_probes_reject_changed_non_rust_example_inputs_before_execution(self):
        self.declare_probe_workspace(rust_consumer=False)
        data = self.root / "crates/fixture/examples/data/expected.json"
        commands, _ = self.simulate_probes(after_build=lambda: data.write_bytes(b"changed"))
        with self.assertRaisesRegex(ValueError, "sources or tools changed"):
            driver.accept_manifest(self.root, self.environment, desktop=True)
        self.assertEqual(len(commands), 4)
        self.assertEqual(list(self.root.rglob("fixture-windows.json")), [])

    def declare_single_fixture(self):
        self.support.side_effect = support_inputs
        manifest = self.root / "sdk-tooling.toml"
        manifest.write_text(
            f"""
            [checks.windows_rust]
            name = "fixture-windows"
            check = ["--workspace"]
            build = ["--release", "--example", "package_identity"]
            executable = "release/examples/{SINGLE}"
            static_crt = true
            packaged_desktop = true
            """,
            encoding="utf-8",
        )
        return manifest

    def simulate_single_fixture(self, *, after_run=None):
        commands = []

        def run(command, *, cwd, env, check, timeout=None):
            self.assertTrue(check)
            commands.append(command)
            original_flags = self.environment.get("CARGO_ENCODED_RUSTFLAGS")
            if command[:2] == ("cargo", "build"):
                self.assertEqual(command[2:5], ("--release", "--example", "package_identity"))
                self.assertEqual(cwd, self.root)
                self.assertEqual(
                    env["CARGO_ENCODED_RUSTFLAGS"],
                    f"{original_flags}\x1f-Ctarget-feature=+crt-static",
                )
                build = command[command.index("--target-dir") + 1] / TARGET / "release/examples"
                build.mkdir(parents=True)
                (build / SINGLE).write_bytes(X64_PE)
                (build / "unstaged.dll").touch()
            else:
                self.assertEqual(env.get("CARGO_ENCODED_RUSTFLAGS"), original_flags)
                if command[0] == "cargo":
                    self.assertEqual(cwd, self.root)
                    return
                executable, *arguments = command
                self.assertEqual(executable.name, SINGLE)
                self.assertEqual(executable.parent.name, "consumer")
                self.assertEqual([path.name for path in executable.parent.iterdir()], [SINGLE])
                self.assertEqual(executable.read_bytes(), X64_PE)
                if arguments:
                    self.assertEqual(arguments, ["--verify-msix"])
                    self.assertEqual(cwd, executable.parent.parent / "msix")
                    self.assertEqual(list(cwd.iterdir()), [])
                    self.assertEqual(timeout, 180)
                else:
                    self.assertEqual(cwd, executable.parent)
                    self.assertIsNone(timeout)
                if after_run is not None:
                    after_run(executable, arguments)

        self.enterContext(patch.object(driver.subprocess, "run", side_effect=run))
        self.enterContext(patch("builtins.print"))
        self.environment["CARGO_ENCODED_RUSTFLAGS"] = "--cfg\x1ffixture"
        return commands

    def test_single_fixture_records_local_and_packaged_receipt_provenance(self):
        manifest = self.declare_single_fixture()
        commands = self.simulate_single_fixture()
        for packaged in (False, True):
            with self.subTest(packaged=packaged):
                commands.clear()
                if packaged:
                    self.environment.update(
                        GITHUB_ACTIONS="true", RUNNER_ENVIRONMENT="github-hosted"
                    )
                receipt = driver.accept_manifest(
                    self.root, self.environment, packaged_desktop=packaged
                )
                self.assertEqual(
                    [command[1] for command in commands[:4]], ["fetch", "clippy", "test", "build"]
                )
                (executable,) = commands[4]
                self.assertFalse(executable.parent.parent.exists())
                self.assertEqual(commands[5:], [(executable, "--verify-msix")] if packaged else [])
                evidence = json.loads(receipt.read_bytes())
                self.assertEqual(evidence["source"], COMMIT)
                self.assertEqual(evidence["workspaceFingerprint"], FINGERPRINT)
                self.assertEqual(
                    evidence["supportInputs"][manifest.name], driver.artifacts.file_sha256(manifest)
                )
                self.assertEqual(
                    evidence["fixtureExecutables"], {SINGLE: hashlib.sha256(X64_PE).hexdigest()}
                )
                self.assertNotIn("gitSources", evidence)
                self.assertIs(evidence["packagedDesktop"], packaged)

    def test_single_fixture_rejects_a_staged_non_x64_pe_before_execution(self):
        self.declare_single_fixture()
        commands = self.simulate_single_fixture()
        request = driver._NativeAcceptance.request
        workspace = None

        def corrupt_staged_pe(native, operation, **arguments):
            nonlocal workspace
            if operation == "plan":
                workspace = arguments["workspace"]
            result = request(native, operation, **arguments)
            if operation == "capture-fixtures":
                (workspace / "consumer" / SINGLE).write_bytes(
                    X64_PE[:-2] + struct.pack("<H", 0xAA64)
                )
            return result

        with (
            patch.object(driver._NativeAcceptance, "request", corrupt_staged_pe),
            self.assertRaisesRegex(ValueError, "fixture executables changed"),
        ):
            driver.accept_manifest(self.root, self.environment)
        self.assertEqual(len(commands), 4)
        self.assertEqual(list(self.root.rglob("fixture-windows.json")), [])

    def test_msix_requires_both_hosted_runner_markers_before_host_setup(self):
        self.declare_single_fixture()
        for markers in (
            {},
            {"GITHUB_ACTIONS": "true"},
            {"RUNNER_ENVIRONMENT": "github-hosted"},
            {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted"},
        ):
            with (
                self.subTest(markers=markers),
                self.assertRaisesRegex(ValueError, "disposable GitHub-hosted"),
            ):
                driver.accept_manifest(self.root, self.environment | markers, packaged_desktop=True)
        self.select_environment.assert_not_called()
        self.support.assert_not_called()

    def test_msix_rejects_fixture_changes_before_and_after_packaged_execution(self):
        self.declare_single_fixture()
        self.environment.update(GITHUB_ACTIONS="true", RUNNER_ENVIRONMENT="github-hosted")

        def mutate_fixture(executable, arguments):
            if bool(arguments) == during_msix:
                executable.write_bytes(X64_PE + b"changed")

        commands = self.simulate_single_fixture(after_run=mutate_fixture)
        for during_msix in (False, True):
            with self.subTest(during_msix=during_msix):
                commands.clear()
                with self.assertRaisesRegex(ValueError, "fixture executables changed"):
                    driver.accept_manifest(self.root, self.environment, packaged_desktop=True)
                self.assertEqual(len(commands), 6 if during_msix else 5)
                self.assertEqual(list(self.root.rglob("fixture-windows.json")), [])

    def test_msix_failure_removes_workspace_without_publishing_receipt(self):
        self.declare_single_fixture()
        self.environment.update(GITHUB_ACTIONS="true", RUNNER_ENVIRONMENT="github-hosted")

        def fail_packaged(_executable, arguments):
            if arguments:
                raise failure

        commands = self.simulate_single_fixture(after_run=fail_packaged)
        for failure in (
            subprocess.CalledProcessError(1, SINGLE),
            subprocess.TimeoutExpired(SINGLE, 180),
        ):
            with self.subTest(failure=failure), self.assertRaises(type(failure)):
                driver.accept_manifest(self.root, self.environment, packaged_desktop=True)
            self.assertFalse(commands[-1][0].parent.parent.exists())
            self.assertEqual(list(self.root.rglob("fixture-windows.json")), [])

    def test_msix_flag_requires_a_declared_fixture(self):
        self.declare()
        with self.assertRaisesRegex(ValueError, "--packaged-desktop requires"):
            driver.accept_manifest(self.root, self.environment, packaged_desktop=True)
        self.select_environment.assert_not_called()

    def test_cli_selects_packaged_desktop_acceptance(self):
        with (
            patch.object(driver.sys, "platform", "win32"),
            patch.object(os, "environ", self.environment),
            patch.object(driver, "accept_manifest") as accept,
        ):
            self.assertEqual(main(["windows-rust", "--packaged-desktop"]), 0)
        accept.assert_called_once_with(
            Path.cwd(), self.environment, desktop=False, packaged_desktop=True, workspace_only=False
        )

    def test_cli_selects_workspace_only_acceptance(self):
        with (
            patch.object(driver.sys, "platform", "win32"),
            patch.object(os, "environ", self.environment),
            patch.object(driver, "accept_manifest") as accept,
        ):
            self.assertEqual(main(["windows-rust", "--desktop", "--workspace-only"]), 0)
        accept.assert_called_once_with(
            Path.cwd(), self.environment, desktop=True, packaged_desktop=False, workspace_only=True
        )
