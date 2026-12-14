import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sdk_tooling import adapters, hosted_windows
from sdk_tooling.__main__ import main


class HostedWindowsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="SDK fixture "))
        ).resolve()
        self.enterContext(patch.object(hosted_windows.sys, "platform", "win32"))

    def test_runs_sdk_owned_command_with_hosted_paths(self):
        root = self.root
        sdk = root / "sdk checkout"
        sdk.mkdir()
        command = ["-m", "tools.native_host", "--architecture", "x86_64"]
        env = {"RUNNER_TEMP": str(root), "SDK_NATIVE_OPTION": "selected"}

        with (
            patch.dict(
                os.environ,
                env
                | {
                    "NAVI_CI_ARTIFACTS": "legacy stale",
                    "VM_RUNNER_ARTIFACTS_DIR": "stale",
                },
                clear=True,
            ),
            patch.object(hosted_windows.subprocess, "run") as run,
        ):
            hosted_windows.run(sdk, command)

        run.assert_called_once_with(
            adapters.python_command(sdk, *command),
            cwd=sdk,
            env=dict(env, VM_RUNNER_ARTIFACTS_DIR=str(root / "sdk-acceptance")),
            check=True,
        )

    def test_rejects_a_relative_runner_temporary_path(self):
        with (
            patch.dict(os.environ, {"RUNNER_TEMP": "relative"}, clear=True),
            patch.object(hosted_windows.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(SystemExit, "absolute runner temporary directory"):
                hosted_windows.run(self.root, ["tools/windows.py"])

        run.assert_not_called()

    def test_local_acceptance_disposes_only_its_own_output(self):
        root = self.root
        retained = root / "runner artifacts"
        paths = []

        def run(argv, *, cwd, env, check):
            self.assertEqual(argv, adapters.python_command(root, "verify.py"))
            self.assertTrue(check)
            self.assertEqual(cwd, root)
            self.assertNotIn("RUNNER_TEMP", env)
            output = Path(env["VM_RUNNER_ARTIFACTS_DIR"])
            output.mkdir()
            paths.append(output)

        for artifacts in (None, retained):
            env = {}
            if artifacts is not None:
                env["VM_RUNNER_ARTIFACTS_DIR"] = str(artifacts)
            with (
                self.subTest(artifacts=artifacts),
                patch.object(Path, "cwd", return_value=root),
                patch.dict(os.environ, env, clear=True),
                patch.object(hosted_windows.subprocess, "run", side_effect=run),
            ):
                main(["windows", "verify.py"])

        self.assertFalse(paths[0].parent.exists())
        self.assertEqual(paths[1], retained)
        self.assertTrue(retained.is_dir())

    def test_installs_the_pinned_generator_for_the_driver(self):
        root = self.root
        sdk = root / "SDK"
        sdk.mkdir()
        (sdk / "mise.toml").write_text(
            '[tools]\n"cargo:cbindgen" = { version = "0.29.4", os = ["macos"] }\n',
            encoding="utf-8",
        )
        command = ["-m", "distribution.verify_windows"]
        environment = {"RUNNER_TEMP": str(root), "PATH": "original path"}
        events = []

        def run(argv, *, cwd, env, check):
            self.assertEqual(cwd, sdk)
            self.assertTrue(check)
            if argv[0] == "cargo":
                installation = argv[argv.index("--root") + 1]
                self.assertEqual(installation.parent, root)
                self.assertEqual(
                    argv,
                    [
                        "cargo",
                        "install",
                        "--locked",
                        "--version",
                        "=0.29.4",
                        "--root",
                        installation,
                        "cbindgen",
                    ],
                )
                (installation / "bin").mkdir()
                (installation / "bin" / "cbindgen.exe").touch()
                events.append(("install", installation))
            else:
                self.assertEqual(argv, adapters.python_command(sdk, *command))
                events.append(("acceptance", env["PATH"]))

        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(
                hosted_windows.c_headers, "generated_declarations", return_value=(sdk, [object()])
            ),
            patch.object(hosted_windows.c_headers, "prepare_generated") as generated,
            patch.object(hosted_windows.subprocess, "run", side_effect=run),
        ):
            hosted_windows.run(sdk, command)

        installation = events[0][1]
        path = os.pathsep.join((str(installation / "bin"), environment["PATH"]))
        self.assertEqual(events, [("install", installation), ("acceptance", path)])
        generated.assert_not_called()
        self.assertFalse(installation.exists())

    def test_generated_headers_require_an_exact_cbindgen_pin(self):
        root = self.root
        for version in ("latest", "0.29", "~0.29.4"):
            with self.subTest(version=version):
                (root / "mise.toml").write_text(
                    f'[tools]\n"cargo:cbindgen" = "{version}"\n', encoding="utf-8"
                )
                with self.assertRaisesRegex(ValueError, "exact cargo:cbindgen"):
                    hosted_windows._cbindgen_pin(root)

    def test_prepares_only_a_valid_x64_generator_from_outside_the_candidate(self):
        for case, warm, installed, accepted in (
            ("cold", False, "cbindgen 0.29.4", True),
            ("warm", True, "cbindgen 0.29.4", True),
            ("outdated", True, "cbindgen 0.29.3", False),
        ):
            with self.subTest(case=case):
                root = self.root / case
                root.mkdir()
                tools = root / "sdk-cbindgen/0.29.4"
                binary = tools / "bin/cbindgen.exe"

                def write_binary():
                    binary.parent.mkdir(parents=True)
                    binary.touch()

                if warm:
                    write_binary()

                def run(argv, *, cwd, env, check):
                    self.assertEqual(cwd, root)
                    self.assertTrue(check)
                    toolchain = "1.99.1-x86_64-pc-windows-msvc"
                    if argv[0] == "rustup":
                        self.assertEqual(argv[:4], ["rustup", "toolchain", "install", toolchain])
                        return
                    self.assertEqual(argv[:3], ["cargo", f"+{toolchain}", "install"])
                    self.assertEqual(argv[argv.index("--root") + 1], tools)
                    self.assertEqual(argv[argv.index("--target") + 1], "x86_64-pc-windows-msvc")
                    self.assertEqual(argv[argv.index("--version") + 1], "=0.29.4")
                    write_binary()

                with (
                    patch.object(hosted_windows.windows, "require_pe_machine") as require_machine,
                    patch.object(
                        hosted_windows.subprocess, "check_output", return_value=installed
                    ) as version,
                    patch.object(hosted_windows.subprocess, "run", side_effect=run) as command,
                ):
                    if accepted:
                        hosted_windows.prepare_cbindgen_cache(root, "0.29.4", "1.99.1", warm=warm)
                    else:
                        with self.assertRaisesRegex(ValueError, "differs from the SDK pin"):
                            hosted_windows.prepare_cbindgen_cache(
                                root, "0.29.4", "1.99.1", warm=warm
                            )
                    require_machine.assert_called_once_with(binary, "x64")
                    self.assertEqual(version.call_args.args[0], [binary, "--version"])
                    self.assertEqual(command.call_count, 0 if warm else 2)

    def test_existing_sdk_plans_can_pass_the_old_flag(self):
        root = self.root
        sdk = root / "SDK"
        sdk.mkdir()
        (sdk / "mise.toml").write_text('[tools]\n"cargo:cbindgen" = "0.29.4"\n')
        binary = root / "sdk-cbindgen/0.29.4/bin/cbindgen.exe"
        binary.parent.mkdir(parents=True)
        binary.touch()
        flags = {"RUNNER_TEMP": str(root), "SDK_TOOLING_HOSTED_CBINDGEN_CACHE": "true"}
        with (
            patch.object(Path, "cwd", return_value=sdk),
            patch.dict(os.environ, flags, clear=True),
            patch.object(
                hosted_windows.c_headers, "generated_declarations", return_value=(sdk, [object()])
            ),
            patch.object(hosted_windows.c_headers, "prepare_generated") as generated,
            patch.object(hosted_windows.subprocess, "run") as run,
        ):
            command = ["-m", "distribution.verify_windows"]
            main(["windows", *command])
        generated.assert_not_called()
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], adapters.python_command(sdk, *command))
        self.assertEqual(run.call_args.kwargs["env"]["PATH"], str(binary.parent))
        self.assertNotIn("SDK_TOOLING_HOSTED_CBINDGEN_CACHE", run.call_args.kwargs["env"])

    def test_manifest_acceptance_uses_the_same_pinned_hosted_environment(self):
        root = self.root
        (root / "mise.toml").write_text('[tools]\n"cargo:cbindgen" = "0.29.4"\n')
        binary = root / "sdk-cbindgen/0.29.4/bin/cbindgen.exe"
        binary.parent.mkdir(parents=True)
        binary.touch()
        env = {
            "RUNNER_TEMP": str(root),
            "SDK_TOOLING_HOSTED_CBINDGEN_CACHE": "true",
            "NAVI_CI_ARTIFACTS": "stale",
        }
        with (
            patch.object(Path, "cwd", return_value=root),
            patch.dict(os.environ, env, clear=True),
            patch.object(
                hosted_windows.c_headers, "generated_declarations", return_value=(root, [object()])
            ),
            patch.object(hosted_windows.windows_delivery, "accept_manifest") as accept,
            patch.object(hosted_windows, "python_command") as python,
        ):
            main(["windows", "accept"])

        python.assert_not_called()
        accept.assert_called_once_with(
            root,
            env={
                "RUNNER_TEMP": str(root),
                "PATH": str(binary.parent),
                "VM_RUNNER_ARTIFACTS_DIR": str(root / "sdk-acceptance"),
            },
        )
