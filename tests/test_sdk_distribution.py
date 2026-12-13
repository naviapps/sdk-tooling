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
from unittest.mock import Mock, call, patch

from sdk_tooling import distribution
from sdk_tooling.__main__ import main
from sdk_tooling.adapters import producer_tooling_revision
from sdk_tooling.distribution import load_plan
from tests.git_fixtures import fixture_git

SCRIPT = Path(__file__).resolve().parents[1] / "ci/check_distribution.py"
DISPATCH = runpy.run_path(str(SCRIPT))
PREPARE_RUST = ["sdk-tooling", "distribution", "prepare-rust"]
DARWIN_TARGETS = ("rustup", "target", "add", "aarch64-apple-darwin", "x86_64-apple-darwin")
LOCKED_FETCH = ("cargo", "fetch", "--locked")


class DistributionTests(unittest.TestCase):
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

    def test_distribution_plan_preserves_rust_preparation_without_running_it(self):
        with patch.object(distribution.subprocess, "run") as run:
            plan = self.distribution_plan(
                """
                [distribution.macos]
                commands = [["sdk-tooling", "distribution", "prepare-rust"], ["sdk-tooling", "xcframework", "--ensure"]]
                """
            )
        self.assertEqual(
            plan, {"macos": [PREPARE_RUST, ["sdk-tooling", "xcframework", "--ensure"]]}
        )
        run.assert_not_called()

    def test_prepare_rust_uses_platform_requirements_in_the_selected_checkout(self):
        with tempfile.TemporaryDirectory(prefix="SDK test ") as disposable:
            root = Path(disposable).resolve()
            for platform, commands in (
                ("darwin", (DARWIN_TARGETS, LOCKED_FETCH)),
                ("win32", (("rustup", "install", "--no-self-update"),)),
            ):
                with (
                    self.subTest(platform=platform),
                    patch.object(distribution.sys, "platform", platform),
                    patch.object(distribution.subprocess, "run") as run,
                ):
                    self.assertEqual(main(["distribution", "prepare-rust", "--root", str(root)]), 0)
                    self.assertEqual(
                        run.call_args_list,
                        [call(command, cwd=root, check=True) for command in commands],
                    )

    def test_prepare_rust_refuses_an_unsupported_platform_before_running_commands(self):
        with (
            patch.object(distribution.sys, "platform", "linux"),
            patch.object(distribution.subprocess, "run") as run,
            self.assertRaises(SystemExit),
        ):
            main(["distribution", "prepare-rust"])
        run.assert_not_called()

    def test_prepare_rust_stops_before_fetching_when_target_installation_fails(self):
        root = Path.cwd().resolve()
        failure = subprocess.CalledProcessError(1, DARWIN_TARGETS)
        with (
            patch.object(distribution.sys, "platform", "darwin"),
            patch.object(distribution.subprocess, "run", side_effect=failure) as run,
            self.assertRaises(SystemExit),
        ):
            main(["distribution", "prepare-rust"])
        run.assert_called_once_with(DARWIN_TARGETS, cwd=root, check=True)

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
                    PREPARE_RUST,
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
                    self.assertIn("shared $$tooling", run.call_args.args[1]["SDK_TOOLING"])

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

    def test_native_generation_follows_pristine_checks_and_archives_the_verified_build(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable).resolve()
            source = root / "sdk"
            source.mkdir()
            (source / "Package.swift").touch()
            (source / "Makefile").touch()
            shipped = source / "Artifacts/native-build.json"
            shipped.parent.mkdir()
            shipped.write_text("committed artifact\n", encoding="utf-8")
            git = partial(fixture_git, source)
            git("init", "--quiet", "--initial-branch=main")
            git("add", "--", "Package.swift", "Makefile", "Artifacts")
            git("commit", "--quiet", "-m", "Track framework")
            revision = git("rev-parse", "HEAD")
            tooling = root / "pinned tooling"
            runner = tooling / "ci/run_sdk_tooling.py"
            runner.parent.mkdir(parents=True)
            runner.touch()
            output = root / "generated archive"
            env = {"GITHUB_SHA": revision}
            execute = DISPATCH["execute"]
            fetch = ["cargo", "fetch", "--locked"]
            for fetch_in_plan in (False, True):
                with (
                    self.subTest(fetch_in_plan=fetch_in_plan),
                    patch.dict(execute.__globals__) as globals_,
                ):
                    installed = ["make", "test-installed-consumers"]
                    plan = {"macos": ([fetch] if fetch_in_plan else []) + [installed]}
                    invocations = []

                    def run(checkout, environment, *command, stdout=None):
                        self.assertEqual(checkout, source)
                        self.assertEqual(environment["GITHUB_SHA"], env["GITHUB_SHA"])
                        invocations.append(command)
                        if command[:2] == ("git", "ls-tree"):
                            return git(*command[1:])
                        if stdout == subprocess.PIPE:
                            return json.dumps(plan)
                        if command[-4:] == ("distribution", "check", "--platform", "macos"):
                            self.assertEqual(
                                shipped.read_text(encoding="utf-8"), "committed artifact\n"
                            )

                    globals_["run"] = run
                    execute(
                        source,
                        "macos",
                        plan,
                        env,
                        tooling,
                        xcframework_output=output,
                    )
                    pinned_cli = (sys.executable, "-I", "-B", str(runner))
                    expected = [
                        (*pinned_cli, "distribution", "plan"),
                        (*pinned_cli, "distribution", "check", "--platform", "macos"),
                        (
                            "git",
                            "ls-tree",
                            "--name-only",
                            revision,
                            "--",
                            "Artifacts",
                            "Package.swift",
                            "mise.toml",
                            "GNUmakefile",
                            "Makefile",
                            "makefile",
                        ),
                        ("rustup", "target", "add", "aarch64-apple-darwin", "x86_64-apple-darwin"),
                    ]
                    if not fetch_in_plan:
                        expected.append(tuple(fetch))
                    self.assertEqual(
                        invocations,
                        [
                            *expected,
                            (*pinned_cli, "xcframework"),
                            ("make", "test"),
                            (*pinned_cli, "swift-consumer", "--distribution"),
                            (
                                *pinned_cli,
                                "xcframework-archive",
                                "--output",
                                str(output),
                                "--revision",
                                env["GITHUB_SHA"],
                            ),
                        ],
                    )

    def test_distributor_reuses_the_framework_prepared_by_the_source_plan(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable).resolve()
            source = root / "sdk"
            source.mkdir()
            git = partial(fixture_git, source)
            git("init", "--quiet", "--initial-branch=main")
            (source / ".gitignore").write_text("/Artifacts/\n", encoding="utf-8")
            git("add", "--", ".gitignore")
            git("commit", "--quiet", "-m", "Source-only SDK")
            revision = git("rev-parse", "HEAD")
            runner = root / "pinned tooling/ci/run_sdk_tooling.py"
            runner.parent.mkdir(parents=True)
            runner.touch()
            execute = DISPATCH["execute"]
            cli = (sys.executable, "-I", "-B", str(runner))
            output = root / "archive"
            artifacts = source / "Artifacts"
            for commands in (
                [list(DARWIN_TARGETS), list(LOCKED_FETCH), ["make", "check-distribution"]],
                [
                    list(DARWIN_TARGETS),
                    list(LOCKED_FETCH),
                    ["sdk-tooling", "xcframework", "--ensure"],
                ],
                [PREPARE_RUST, ["sdk-tooling", "xcframework", "--ensure"]],
            ):
                plan = {"macos": commands}
                with self.subTest(commands=commands), patch.dict(execute.__globals__) as globals_:

                    def run(checkout, _environment, *command, stdout=None):
                        self.assertEqual(checkout, source)
                        if command[:2] == ("git", "ls-tree"):
                            self.assertTrue(artifacts.is_dir())
                            return git(*command[1:])
                        if stdout == subprocess.PIPE:
                            return json.dumps(plan)
                        if command[-4:] == ("distribution", "check", "--platform", "macos"):
                            artifacts.mkdir(exist_ok=True)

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
                        (*cli, "distribution", "plan"),
                        (*cli, "distribution", "check", "--platform", "macos"),
                        (
                            "git",
                            "ls-tree",
                            "--name-only",
                            revision,
                            "--",
                            "Artifacts",
                            "Package.swift",
                            "mise.toml",
                            "GNUmakefile",
                            "Makefile",
                            "makefile",
                        ),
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
            (source / "Package.swift").touch()
            (source / "mise.toml").touch()
            git("add", "--", "Package.swift", "mise.toml")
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
                if command[-4:] == ("distribution", "check", "--platform", "macos"):
                    # A file produced during distribution does not select the historical path.
                    (source / "Makefile").touch()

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

    def test_legacy_pin_requires_the_exact_mise_task(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable)
            url = "https://github.com/example-org/verification-tools.git"
            config = root / "mise.toml"
            prefix = f"uvx --from git+{url}@"
            suffix = " sdk-tooling"
            revision = "b" * 40

            def write(location):
                config.write_text(
                    f"[tasks.sdk-tooling]\nrun = {json.dumps(location)}\n", encoding="utf-8"
                )

            with self.assertRaisesRegex(ValueError, "mise.toml"):
                producer_tooling_revision(root, url)
            write(prefix + revision + suffix)
            self.assertEqual(producer_tooling_revision(root, url), revision)
            for location in (
                prefix + "main" + suffix,
                prefix + revision + "&token=override" + suffix,
                prefix.replace(url, "https://github.com/example-org/other.git") + revision + suffix,
                prefix + revision + " another-cli",
            ):
                with self.subTest(location=location):
                    write(location)
                    with self.assertRaises(ValueError):
                        producer_tooling_revision(root, url)

    def test_explicit_producer_pin_does_not_require_mise_or_fall_back_when_invalid(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable)
            url = "https://github.com/example-org/verification-tools.git"
            revision = "c" * 40
            config = root / "sdk-tooling.toml"
            config.write_text(
                f'[tooling]\nrevision = "{revision}"\n[distribution.linux]\n'
                'commands = [["make", "check"]]\n',
                encoding="utf-8",
            )
            self.assertEqual(producer_tooling_revision(root, url), revision)
            self.assertEqual(load_plan(root), {"linux": [["make", "check"]]})
            (root / "mise.toml").write_text(
                f'[tasks.sdk-tooling]\nrun = "uvx --from git+{url}@{revision} sdk-tooling"\n',
                encoding="utf-8",
            )
            config.write_text('[tooling]\nrevision = "main"\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "full lowercase Git SHA"):
                producer_tooling_revision(root, url)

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
