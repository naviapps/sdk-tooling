"""Check the SDK-owned distribution plan, source identity and credential boundaries."""

import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from functools import partial
from pathlib import Path
from textwrap import dedent
from unittest.mock import Mock, patch

from sdk_tooling.distribution import load_plan
from sdk_tooling.manifest import tooling_revision
from tests.git_fixtures import fixture_git

SCRIPT = Path(__file__).resolve().parents[1] / "ci/check_distribution.py"
DISPATCH = runpy.run_path(str(SCRIPT))


class DistributionTests(unittest.TestCase):
    def write_native_products(self, source, *generated):
        artifacts = []
        for index, mode in enumerate(generated, start=1):
            name = f"product{index}"
            ffi = source / "crates" / name
            ffi.mkdir(parents=True)
            (ffi / "Cargo.toml").write_text(
                f'[package]\nname = "{name}"\n'
                "[package.metadata.c-bindings]\n"
                f'module = "CProduct{index}"\ngenerated = {json.dumps(mode)}\n',
                encoding="utf-8",
            )
            artifacts.append(
                f'[[native.artifacts]]\nid = "{name}"\nsymbol_prefix = "{name}_"\n'
                f'ffi = "crates/{name}"\nminimum_macos = "26.0"\n'
            )
        (source / "sdk-tooling.toml").write_text("\n".join(artifacts), encoding="utf-8")

    def distribution_plan(self, content):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable)
            (root / "sdk-tooling.toml").write_text(dedent(content), encoding="utf-8")
            return load_plan(root)

    def test_distribution_plan_uses_the_projects_commands(self):
        plan = self.distribution_plan(
            """
            [checks.swift]
            inputs = ["Package.swift"]

            [distribution.macos]
            commands = [
              ["cargo", "fetch", "--locked"],
              ["python", "checks/consumer.py", "--artifacts", "{temp}/sdk artifacts"],
            ]

            [distribution.windows]
            commands = [["sdk-tooling", "windows", "-m", "distribution.verify_windows"]]
            """
        )
        self.assertEqual(
            plan,
            {
                "macos": [
                    ["cargo", "fetch", "--locked"],
                    ["python", "checks/consumer.py", "--artifacts", "{temp}/sdk artifacts"],
                ],
                "windows": [["sdk-tooling", "windows", "-m", "distribution.verify_windows"]],
            },
        )

    def test_distribution_plan_accepts_a_project_with_only_one_platform(self):
        for platform in ("macos", "windows", "linux"):
            with self.subTest(platform=platform):
                plan = self.distribution_plan(
                    f'[distribution.{platform}]\ncommands = [["make", "check"]]'
                )
                self.assertEqual(set(plan), {platform})

    def test_distribution_plan_rejects_unknown_settings_and_invalid_commands(self):
        plans = (
            "[distribution]",
            '[distribution.freebsd]\ncommands = [["make", "check"]]',
            '[distribution.macos]\ncommands = [["make", "check"]]\nrunner = "custom"',
            "[distribution.macos]",
            '[distribution.macos]\ncommands = "make check"',
            '[distribution.macos]\ncommands = ["make", "check"]',
            "[distribution.macos]\ncommands = []",
            "[distribution.macos]\ncommands = [[]]",
            '[distribution.macos]\ncommands = [["", "check"]]',
            '[distribution.macos]\ncommands = [["make", 1]]',
            '[distribution.macos]\ncommands = [["make", "first\\nsecond"]]',
        )
        for content in plans:
            with self.subTest(content=content), self.assertRaises(ValueError):
                self.distribution_plan(content)

    def test_local_and_hosted_plans_preserve_literal_arguments(self):
        with tempfile.TemporaryDirectory() as disposable:
            source = Path(disposable).resolve()
            config = source / "sdk-tooling.toml"
            config.write_text('[distribution.macos]\ncommands = [["make", " "]]', encoding="utf-8")
            expected = {"macos": [["make", " "]]}
            self.assertEqual(load_plan(source), expected)

            config.write_text('[distribution.macos]\ncommands = [["make", ""]]', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "argv arrays"):
                load_plan(source)

    def test_hosted_plan_selects_only_declared_platforms(self):
        with tempfile.TemporaryDirectory() as disposable:
            source = Path(disposable).resolve()
            (source / "sdk-tooling.toml").write_text("[native]\n", encoding="utf-8")
            pin = "b" * 40
            normal = {
                "linux": [["make", "check"]],
                "macos": [["make", "check-distribution"]],
                "windows": [["cargo", "test", "--locked"]],
            }
            workflow_plan = DISPATCH["workflow_plan"]
            self.assertEqual(
                workflow_plan(source, normal, pin),
                {
                    "platforms": '["macos", "windows", "linux"]',
                    "revision": pin,
                    "xcframeworks": "true",
                    "windows-cbindgen": "",
                    "windows-rust": "",
                },
            )
            linux = workflow_plan(source, {"linux": normal["linux"]}, pin)
            self.assertEqual(json.loads(linux["platforms"]), ["linux"])
            self.assertEqual(linux["xcframeworks"], "false")

    def test_hosted_windows_distribution_exposes_only_an_exact_cbindgen_pin(self):
        with tempfile.TemporaryDirectory() as disposable:
            source = Path(disposable).resolve()
            hosted = {
                "windows": [
                    ["rustup", "install", "--no-self-update"],
                    ["sdk-tooling", "windows", "-m", "distribution.verify_windows"],
                ]
            }
            plan = DISPATCH["workflow_plan"]
            for setting, wanted in (
                ('"0.29.4"', "0.29.4"),
                ('{ version = "0.29.4", os = ["macos"] }', "0.29.4"),
                ('"latest"', ""),
                ('"0.29"', ""),
            ):
                with self.subTest(setting=setting):
                    (source / "mise.toml").write_text(f'[tools]\n"cargo:cbindgen" = {setting}\n')
                    self.assertEqual(plan(source, hosted, "a" * 40)["windows-cbindgen"], wanted)
            for channel, wanted in (("1.99.1", "1.99.1"), ("nightly", ""), ("stable", "")):
                with self.subTest(channel=channel):
                    (source / "rust-toolchain.toml").write_text(
                        f'[toolchain]\nchannel = "{channel}"\n'
                    )
                    self.assertEqual(plan(source, hosted, "a" * 40)["windows-rust"], wanted)

    def test_windows_producer_gets_the_runner_temp_and_sanitized_environment(self):
        with tempfile.TemporaryDirectory(prefix="distribution test ") as disposable:
            root = Path(disposable).resolve()
            tooling = root / "pinned tooling"
            launcher = tooling / "ci/run_sdk_tooling.py"
            launcher.parent.mkdir(parents=True)
            launcher.write_text(
                dedent(
                    """
                    import os, sys, tempfile
                    from pathlib import Path

                    if sys.argv[1:] == ["distribution", "plan"]:
                        print('{"windows": [["make", "check"]]}')
                    else:
                        assert sys.argv[1:] == ["distribution", "check", "--platform", "windows"]
                        assert Path(tempfile.gettempdir()).resolve() == Path(os.environ["RUNNER_TEMP"])
                        assert os.environ["GITHUB_SHA"] == "a" * 40
                        assert "GH_TOKEN" not in os.environ
                        Path("executed").touch()
                    """
                ),
                encoding="utf-8",
            )
            plan = {"windows": [["make", "check"]]}
            with patch.dict(os.environ, GH_TOKEN="test", RUNNER_TEMP=str(root)):
                env = DISPATCH["child_environment"]("a" * 40)
            DISPATCH["execute"](root, "windows", plan, env, tooling)
            self.assertTrue((root / "executed").is_file())

    def test_macos_checks_the_producer_plan_after_mise_setup(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable)
            (root / "mise.toml").touch()
            launcher = root / "shared $tooling's path" / "ci/run_sdk_tooling.py"
            launcher.parent.mkdir(parents=True)
            launcher.touch()
            plan = {"macos": [["make", "check-distribution"]]}
            cli = DISPATCH["pinned_cli"](launcher.parents[1])
            execute = DISPATCH["execute"]
            for matching in (True, False):
                producer = plan if matching else {"macos": [["make", "changed"]]}
                with self.subTest(matching=matching), patch.dict(execute.__globals__) as globals_:
                    run = globals_["run"] = Mock(
                        side_effect=[None, None, json.dumps(producer), None]
                    )
                    if matching:
                        execute(root, "macos", plan, {}, launcher.parents[1])
                    else:
                        with self.assertRaisesRegex(ValueError, "different distribution plan"):
                            execute(root, "macos", plan, {}, launcher.parents[1])
                    commands = [call.args[2:] for call in run.call_args_list]
                    expected = [
                        ("mise", "trust", "mise.toml"),
                        ("mise", "install"),
                        (*cli, "distribution", "plan"),
                    ]
                    if matching:
                        expected.append(
                            (
                                "mise",
                                "exec",
                                "--",
                                *cli,
                                "distribution",
                                "check",
                                "--platform",
                                "macos",
                            )
                        )
                    self.assertEqual(commands, expected)
                    self.assertTrue(
                        all("SDK_TOOLING" not in call.args[1] for call in run.call_args_list)
                    )

    def test_missing_distribution_launchers_fail_before_running_commands(self):
        with tempfile.TemporaryDirectory() as disposable, patch.object(subprocess, "run") as run:
            root = Path(disposable).resolve()
            execute = DISPATCH["execute"]
            for platform, output in (("windows", None), ("macos", root / "out")):
                with (
                    self.subTest(platform=platform),
                    self.assertRaisesRegex(ValueError, "must provide ci/run_sdk_tooling.py"),
                ):
                    execute(
                        root,
                        platform,
                        {platform: [["make"]]},
                        {},
                        root / "tooling",
                        xcframework_output=output,
                    )
            run.assert_not_called()

    def test_linked_pinned_launcher_fails_before_running_commands(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable).resolve()
            tooling = root / "tooling"
            launcher = tooling / "ci/run_sdk_tooling.py"
            launcher.parent.mkdir(parents=True)
            outside = root / "outside.py"
            outside.touch()
            try:
                launcher.symlink_to(outside)
            except OSError as error:
                if getattr(error, "winerror", None) == 1314:
                    self.skipTest("Windows denied symlink creation (WinError 1314)")
                raise
            with self.assertRaisesRegex(ValueError, "must provide ci/run_sdk_tooling.py"):
                DISPATCH["execute"](root, "windows", {}, {}, tooling)

    def test_native_generation_runs_only_for_macos_with_a_regular_native_declaration(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable).resolve()
            select = DISPATCH["builds_xcframeworks"]
            manifest = root / "sdk-tooling.toml"
            self.assertFalse(select(root, "macos"))
            manifest.write_text('[distribution.macos]\ncommands = [["make", "check"]]\n')
            self.assertFalse(select(root, "macos"))
            with manifest.open("a") as output:
                output.write("\n[native]\n")
            self.assertTrue(select(root, "macos"))
            self.assertFalse(select(root, "windows"))
            manifest.unlink()
            manifest.mkdir()
            with self.assertRaisesRegex(ValueError, r"ordinary sdk-tooling\.toml"):
                select(root, "macos")

    def test_hosted_native_generation_requires_a_source_only_checkout(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable).resolve()
            launcher = root / "tooling/ci/run_sdk_tooling.py"
            launcher.parent.mkdir(parents=True)
            launcher.touch()
            execute = DISPATCH["execute"]
            for tracked, message in (
                ("Artifacts\n", "source-only SDK checkouts"),
                ("Package.swift\n", "requires a checked-in mise.toml"),
            ):
                with (
                    self.subTest(tracked=tracked),
                    patch.dict(execute.__globals__) as globals_,
                    self.assertRaisesRegex(ValueError, message),
                ):
                    checked = globals_["run"] = Mock(return_value=tracked)
                    execute(
                        root,
                        "macos",
                        {},
                        {"GITHUB_SHA": "a" * 40},
                        launcher.parents[1],
                        xcframework_output=root / "out",
                    )
                checked.assert_called_once_with(
                    root,
                    {"GITHUB_SHA": "a" * 40},
                    "git",
                    "ls-tree",
                    "--name-only",
                    "a" * 40,
                    "--",
                    "Artifacts",
                    "Package.swift",
                    "mise.toml",
                    stdout=subprocess.PIPE,
                )

    def test_distributor_reuses_the_framework_prepared_by_the_source_plan(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable).resolve()
            source = root / "sdk"
            source.mkdir()
            git = partial(fixture_git, source)
            git("init", "--quiet", "--initial-branch=main")
            self.write_native_products(source, True)
            (source / ".gitignore").write_text("/Artifacts/\n", encoding="utf-8")
            git("add", "--", ".")
            git("commit", "--quiet", "-m", "Source-only SDK")
            revision = git("rev-parse", "HEAD")
            runner = root / "pinned tooling/ci/run_sdk_tooling.py"
            runner.parent.mkdir(parents=True)
            runner.touch()
            execute = DISPATCH["execute"]
            cli = (sys.executable, "-I", "-B", str(runner))
            output = root / "archive"
            plan = {"macos": [["sdk-tooling", "xcframework", "--ensure"]]}

            def run(checkout, _environment, *command, stdout=None):
                self.assertEqual(checkout, source)
                if command[:2] == ("git", "ls-tree"):
                    return git(*command[1:])
                if stdout == subprocess.PIPE:
                    return json.dumps(plan)
                if command[-4:] == ("distribution", "check", "--platform", "macos"):
                    (source / "Artifacts").mkdir()
                    (source / "Package.swift").touch()

            with patch.dict(execute.__globals__) as globals_:
                checked = globals_["run"] = Mock(side_effect=run)
                execute(
                    source,
                    "macos",
                    plan,
                    {"GITHUB_SHA": revision},
                    runner.parent.parent,
                    xcframework_output=output,
                )
            self.assertEqual(
                [call.args[2:] for call in checked.call_args_list],
                [
                    (
                        "git",
                        "ls-tree",
                        "--name-only",
                        revision,
                        "--",
                        "Artifacts",
                        "Package.swift",
                        "mise.toml",
                    ),
                    (*cli, "distribution", "plan"),
                    (*cli, "distribution", "check", "--platform", "macos"),
                    (*cli, "xcframework", "--ensure"),
                    (
                        *cli,
                        "xcframework-archive",
                        "--output",
                        str(output),
                        "--revision",
                        revision,
                    ),
                ],
            )

    def test_source_only_swift_distribution_uses_mise_after_framework_preparation(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable).resolve()
            source = root / "sdk"
            source.mkdir()
            git = partial(fixture_git, source)
            git("init", "--quiet", "--initial-branch=main")
            self.write_native_products(source, False)
            (source / "Package.swift").touch()
            (source / "mise.toml").touch()
            git("add", "--", ".")
            git("commit", "--quiet", "-m", "Source-only Swift SDK")
            revision = git("rev-parse", "HEAD")
            tooling = root / "pinned tooling"
            runner = tooling / "ci/run_sdk_tooling.py"
            runner.parent.mkdir(parents=True)
            runner.touch()
            cli = (sys.executable, "-I", "-B", str(runner))
            prefix = ("mise", "exec", "--")
            plan = {
                "macos": [
                    ["rustup", "target", "add", "aarch64-apple-darwin", "x86_64-apple-darwin"],
                    ["cargo", "fetch", "--locked"],
                    ["sdk-tooling", "xcframework", "--ensure"],
                ]
            }
            output = root / "archive"
            execute = DISPATCH["execute"]

            def run(checkout, _environment, *command, stdout=None):
                self.assertEqual(checkout, source)
                if command[:2] == ("git", "ls-tree"):
                    return git(*command[1:])
                if stdout == subprocess.PIPE:
                    return json.dumps(plan)

            with patch.dict(execute.__globals__) as globals_:
                checked = globals_["run"] = Mock(side_effect=run)
                execute(
                    source,
                    "macos",
                    plan,
                    {"GITHUB_SHA": revision},
                    tooling,
                    xcframework_output=output,
                )
            self.assertEqual(
                [call.args[2:] for call in checked.call_args_list][5:],
                [
                    (*prefix, *cli, "xcframework", "--ensure"),
                    ("mise", "run", "--skip-deps", "test"),
                    (*prefix, *cli, "swift-consumer", "--distribution"),
                    (
                        *prefix,
                        *cli,
                        "xcframework-archive",
                        "--output",
                        str(output),
                        "--revision",
                        revision,
                    ),
                ],
            )

    def test_hosted_archive_checks_mixed_c_declarations_before_archiving(self):
        with tempfile.TemporaryDirectory() as disposable:
            source = Path(disposable).resolve()
            self.write_native_products(source, True, False)
            tooling = source / "tooling"
            launcher = tooling / "ci/run_sdk_tooling.py"
            launcher.parent.mkdir(parents=True)
            launcher.touch()
            output = source / "archive"
            revision = "a" * 40
            plan = {"macos": [["sdk-tooling", "xcframework", "--ensure"]]}
            cli = (sys.executable, "-I", "-B", str(launcher))
            execute = DISPATCH["execute"]

            with patch.dict(execute.__globals__) as globals_:
                checked = globals_["run"] = Mock(
                    side_effect=["", json.dumps(plan), None, None, None, None]
                )
                execute(
                    source,
                    "macos",
                    plan,
                    {"GITHUB_SHA": revision},
                    tooling,
                    xcframework_output=output,
                )
            self.assertEqual(
                [call.args[2:] for call in checked.call_args_list][1:],
                [
                    (*cli, "distribution", "plan"),
                    (*cli, "distribution", "check", "--platform", "macos"),
                    (*cli, "xcframework", "--ensure"),
                    (*cli, "c-headers", "check"),
                    (*cli, "xcframework-archive", "--output", str(output), "--revision", revision),
                ],
            )

    def test_sdk_child_identity_replaces_workflow_sha_without_credentials(self):
        environment = {
            "NAVI_CI_SOURCE_COMMIT": "a" * 40,
            "NAVI_CI_SOURCE_FINGERPRINT": "b" * 64,
            "NAVI_CI_SOURCES": "manifest.json",
            "NAVI_CI_SOURCE_FILES": "outside-selection.json",
            "navi_ci_source_files_sha256": "d" * 64,
            "NAVI_CI_ARTIFACTS": "outside-artifacts",
            "VM_RUNNER_SOURCE_MANIFEST": "another-source.json",
            "VM_RUNNER_SOURCE_FILES": "another-selection.json",
            "VM_RUNNER_ARTIFACTS_DIR": "another-output",
            "vm_runner_tools_root": "another-tools-root",
            "SDK_TOOLING": "unrelated tool command",
            "GITHUB_SHA": "a" * 40,
            "GITHUB_TOKEN": "test token",
            "GH_TOKEN": "test token",
            "ACTIONS_RUNTIME_TOKEN": "test token",
            "MISE_GITHUB_TOKEN": "test token",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
            "GIT_CONFIG_VALUE_0": "unrelated authorization header",
            "GIT_CONFIG_VALUE_1": "unrelated credential helper",
            "GIT_DIR": "another/.git",
            "git_common_dir": "another/.git",
            "GIT_WORK_TREE": "another",
            "GIT_INDEX_FILE": "another/.git/index",
            "GIT_OBJECT_DIRECTORY": "another/.git/objects",
        }
        with patch.dict(os.environ, environment, clear=True):
            actual = DISPATCH["child_environment"]("c" * 40)
        self.assertEqual(actual["GITHUB_SHA"], "c" * 40)
        self.assertEqual(actual["GIT_CONFIG_KEY_0"], "credential.helper")
        self.assertEqual(actual["GIT_CONFIG_VALUE_0"], "")
        self.assertFalse(
            (environment.keys() - {"GITHUB_SHA", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"})
            & actual.keys()
        )

    def test_hosted_producer_pin_is_declared_in_the_manifest(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable)
            revision = "c" * 40
            distribution = '[distribution.linux]\ncommands = [["make", "check"]]\n'
            config = root / "sdk-tooling.toml"
            config.write_text(f'[tooling]\nrevision = "{revision}"\n' + distribution)
            self.assertEqual(tooling_revision(root), revision)
            self.assertEqual(load_plan(root), {"linux": [["make", "check"]]})
            (root / "mise.toml").write_text(
                "[tasks.sdk-tooling]\n"
                f'run = "uvx --from git+https://github.com/example-org/sdk-tooling.git@{revision} sdk-tooling"\n'
            )
            config.write_text(distribution)
            with self.assertRaisesRegex(ValueError, r"Declare \[tooling\]"):
                tooling_revision(root)
            config.write_text('[tooling]\nrevision = "main"\n' + distribution)
            with self.assertRaisesRegex(ValueError, "full lowercase Git SHA"):
                tooling_revision(root)

    def test_sdk_checkout_rejects_off_main_commit(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable).resolve() / (
                "SDK\ncheckout" if os.name != "nt" else "SDK checkout"
            )
            root.mkdir()
            repository = "example-org/preset-sdk"
            git = partial(fixture_git, root)
            git("init", "--quiet", "--initial-branch=main")
            git("remote", "add", "origin", f"https://github.com/{repository}")
            git("commit", "--quiet", "--allow-empty", "-m", "Public main")
            stable = git("rev-parse", "HEAD")
            git("update-ref", "refs/remotes/origin/main", stable)
            verify = DISPATCH["verify_checkout"]
            verify(root, stable, repository, os.environ, require_main=True)
            with self.assertRaisesRegex(ValueError, "Checkout does not match"):
                verify(root, "a" * 40, repository, os.environ, require_main=True)
            (root / "untracked").touch()
            with self.assertRaisesRegex(ValueError, "requires a clean checkout"):
                verify(root, stable, repository, os.environ, require_main=True)
            (root / "untracked").unlink()
            git("commit", "--quiet", "--allow-empty", "-m", "Unreviewed change")
            with self.assertRaises(subprocess.CalledProcessError):
                verify(root, git("rev-parse", "HEAD"), repository, os.environ, require_main=True)


if __name__ == "__main__":
    unittest.main()
