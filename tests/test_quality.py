"""Static checks respect source ownership, tool pins and failing exit statuses."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from itertools import product
from pathlib import Path
from unittest.mock import patch

from sdk_tooling import quality, vm_environment
from tests.filesystem_fixtures import symlink_or_skip
from tests.git_fixtures import fixture_git


class QualityFixture(unittest.TestCase):
    encoding = None
    newline = None

    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        vm_environment.set_value(os.environ, vm_environment.Variable.SOURCE_FILES, None)
        vm_environment.set_value(os.environ, vm_environment.Variable.SOURCE_FILES_SHA256, None)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def write(self, relative, value=""):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding=self.encoding, newline=self.newline)
        return path


class QualityTests(QualityFixture):
    encoding = "utf-8"
    newline = ""

    def setUp(self):
        super().setUp()
        fixture_git(self.root, "init", "--quiet")

    def test_sources_include_new_files_but_not_ignored_generated_or_vendor_inputs(self):
        self.write(".gitignore", "ignored.py\n")
        for name in [
            "tools/new.py",
            "ignored.py",
            "Artifacts/header.h",
            "ThirdParty/source.py",
            "vendor/package/helper.py",
            "target/generated.c",
            "obj/generated.cs",
        ]:
            self.write(name)
        self.assertEqual(quality.source_files(self.root), [".gitignore", "tools/new.py"])

    def test_source_directory_names_are_not_case_folded_into_generated_outputs(self):
        sources = [
            "Sources/Build/Policy.swift",
            "fixtures/acceptance/macos/Sources/Target/main.swift",
            "tools/build",
        ]
        for name in sources:
            self.write(name)
        fixture_git(self.root, "add", sources[1])
        self.assertEqual(quality.source_files(self.root), sources)

    def test_git_selection_keeps_tracked_ignored_files_and_skips_deleted_files(self):
        self.write(".gitignore", "owned.py\n")
        self.write("owned.py")
        removed = self.write("removed.py")
        fixture_git(self.root, "add", "--force", "owned.py", "removed.py")
        removed.unlink()
        self.assertEqual(quality.source_files(self.root), [".gitignore", "owned.py"])

    def test_git_source_selection_ignores_a_foreign_hook_checkout(self):
        self.write(".gitignore", "decoy.py\n")
        self.write("decoy.py")
        self.write("owned.py")
        with tempfile.TemporaryDirectory() as directory:
            caller = Path(directory).resolve()
            git_dir = caller / ".git"
            fixture_git(caller, "init", "--quiet")
            (caller / "decoy.py").write_bytes(b"")
            fixture_git(caller, "add", "decoy.py")
            with patch.dict(
                os.environ,
                GIT_DIR=str(git_dir),
                GIT_COMMON_DIR=str(git_dir),
                GIT_WORK_TREE=str(caller),
                GIT_INDEX_FILE=str(git_dir / "index"),
            ):
                self.assertEqual(quality.source_files(self.root), [".gitignore", "owned.py"])

    def test_linked_first_party_source_is_rejected(self):
        target = self.write("target/original.py")
        symlink_or_skip(self, self.root / "linked.py", target)
        fixture_git(self.root, "add", "linked.py")
        for target_exists in (True, False):
            with self.subTest(target_exists=target_exists):
                if not target_exists:
                    target.unlink()
                with self.assertRaisesRegex(ValueError, "ordinary first-party"):
                    quality.source_files(self.root)

    def test_tracked_source_below_a_linked_directory_is_rejected(self):
        source = self.write("Sources/Library/main.py")
        fixture_git(self.root, "add", source)
        target = self.root / "target"
        source.parent.rename(target)
        self.write(".gitignore", "/Sources/Library\n")
        symlink_or_skip(self, source.parent, target, target_is_directory=True)
        with self.assertRaisesRegex(
            ValueError, "ordinary first-party files: Sources/Library/main.py"
        ):
            quality.source_files(self.root)

    def test_wrong_tool_version_fails_before_checking_source(self):
        self.write("mise.toml", '[tools]\nruff = "0.17.3"\n')
        with (
            patch.object(quality.shutil, "which", return_value="/tools/ruff"),
            patch.object(quality.subprocess, "check_output", return_value="ruff 0.17.30"),
        ):
            with self.assertRaisesRegex(RuntimeError, "differs from mise.toml"):
                quality.tool(self.root, "ruff")

    def test_missing_tool_does_not_install_or_mutate_the_repository(self):
        self.write("mise.toml", '[tools]\nruff = "0.17.3"\n')
        with (
            patch.object(quality.shutil, "which", return_value=None),
            patch.object(quality.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "mise install"):
                quality.tool(self.root, "ruff")
            run.assert_not_called()

    def test_workflow_check_passes_pinned_linters_and_disables_out_of_scope_tools(self):
        self.write(".github/workflows/ci.yml")
        self.write(".github/actions/example/action.yml")
        self.write(
            "mise.toml",
            '[tools]\njactionlint = "2.6.0"\nshellcheck = "0.11.0"\n'
            'ruff = { version = "0.17.3", os = ["macos", "linux"] }\n',
        )
        executables = {
            name: str(self.root / "tool directory" / name)
            for name in ("jactionlint", "shellcheck", "ruff")
        }
        versions = {
            executables["jactionlint"]: "2.6.0",
            executables["shellcheck"]: "ShellCheck\nversion: 0.11.0",
            executables["ruff"]: "ruff 0.17.3",
        }
        files = quality.source_files(self.root)
        for host, ruff in (
            ("darwin", executables["ruff"]),
            ("linux", executables["ruff"]),
            ("win32", ""),
        ):
            with (
                self.subTest(host=host),
                patch.object(quality.sys, "platform", host),
                patch.object(quality.shutil, "which", side_effect=executables.__getitem__) as find,
                patch.object(
                    quality.subprocess,
                    "check_output",
                    side_effect=lambda args, **_: versions[args[0]],
                ) as version,
                patch.object(quality, "source_files", return_value=files),
                patch.object(quality, "run") as run,
            ):
                self.assertEqual(quality.check(self.root, languages=["data"]), 0)
                run.assert_called_once_with(
                    self.root,
                    [
                        executables["jactionlint"],
                        "--profile=correctness",
                        "--no-online",
                        "--config-file",
                        os.devnull,
                        f"--shellcheck={executables['shellcheck']}",
                        f"--ruff={ruff}",
                        "--pyflakes=",
                        "./.github/actions/example/action.yml",
                        "./.github/workflows/ci.yml",
                    ],
                )
                if not ruff:
                    self.assertNotIn("ruff", [call.args[0] for call in find.call_args_list])
                    self.assertNotIn(
                        executables["ruff"],
                        [call.args[0][0] for call in version.call_args_list],
                    )

    def test_workflow_check_refuses_missing_or_wrong_version_of_applicable_linter(self):
        self.write(".github/workflows/ci.yml")
        self.write(
            "mise.toml",
            '[tools]\njactionlint = "2.6.0"\nshellcheck = "0.11.0"\n',
        )
        for shellcheck, message in (
            (None, "Missing shellcheck"),
            ("/host/shellcheck", "shellcheck differs from mise.toml"),
        ):
            with (
                self.subTest(shellcheck=shellcheck),
                patch.object(
                    quality.shutil, "which", side_effect=["/tools/jactionlint", shellcheck]
                ),
                patch.object(
                    quality.subprocess, "check_output", side_effect=["2.6.0", "version: 0.10.0"]
                ),
                patch.object(quality, "source_files", return_value=[".github/workflows/ci.yml"]),
                patch.object(quality, "run") as run,
            ):
                with self.assertRaisesRegex(RuntimeError, message):
                    quality.check(self.root, languages=["data"])
                run.assert_not_called()

    def test_undeclared_workflow_linters_are_not_discovered_on_path(self):
        self.write("mise.toml", '[tools]\njactionlint = "2.6.0"\n')
        with patch.object(quality.shutil, "which") as find:
            self.assertEqual(
                quality.workflow_linters(self.root),
                ["--shellcheck=", "--ruff=", "--pyflakes="],
            )
        find.assert_not_called()

    def test_tool_pins_read_utf8_independently_of_the_locale(self):
        self.write("mise.toml", '# 日本語\n[tools]\nruff = "0.17.6"\n')
        result = subprocess.run(
            [
                sys.executable,
                "-E",
                "-B",
                "-X",
                "warn_default_encoding",
                "-W",
                "error::EncodingWarning",
                "-c",
                "from pathlib import Path; import sys; from sdk_tooling.quality import tool_pins; "
                "assert tool_pins(Path(sys.argv[1])) == {'ruff': '0.17.6'}",
                self.root,
            ],
            cwd=Path(quality.__file__).resolve().parents[1],
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

    def test_source_and_workflow_checks_share_one_pin_and_version_probe_per_tool(self):
        self.write(
            "mise.toml",
            '[tools]\nruff = "0.17.3"\ndprint = "0.65.0"\nshellcheck = "0.11.0"\n'
            'jactionlint = "2.6.0"\n',
        )
        self.write(".dprint.json", "{}\n")
        self.write("tool.py")
        self.write("tool.sh")
        self.write(".github/workflows/ci.yml")
        versions = {
            "ruff": "0.17.3",
            "dprint": "0.65.0",
            "jactionlint": "2.6.0",
            "shellcheck": "0.11.0",
        }
        files = quality.source_files(self.root)
        with (
            patch.object(quality, "source_files", return_value=files),
            patch.object(quality, "tool_pins", wraps=quality.tool_pins) as pins,
            patch.object(quality.shutil, "which", side_effect=lambda name: name),
            patch.object(
                quality.subprocess,
                "check_output",
                side_effect=lambda argv, **options: versions[argv[0]],
            ) as probe,
            patch.object(quality, "run"),
        ):
            for invocation in (1, 2):
                quality.check(self.root, languages=["python", "shell", "data"])
                self.assertEqual(pins.call_count, invocation)
                self.assertCountEqual(
                    [call.args[0][0] for call in probe.call_args_list],
                    list(versions) * invocation,
                )

    def test_data_uses_dprint_config_discovery_order_within_the_checkout(self):
        configurations = (
            "dprint.json",
            "dprint.jsonc",
            ".dprint.json",
            ".dprint.jsonc",
            ".config/dprint.json",
            ".config/dprint.jsonc",
        )
        for configuration in configurations:
            self.write(configuration, "{}\n")
        self.write("README.md", "# SDK\n")
        self.write("CHANGELOG.md")
        self.write("vendor/README.md")
        for configuration in configurations:
            with (
                self.subTest(configuration=configuration),
                patch.object(quality._DevelopmentTools, "require", return_value="dprint"),
                patch.object(quality, "run") as run,
            ):
                for write in (False, True):
                    quality.check(self.root, write=write, languages=["data"])
                    command = run.call_args.args[1]
                    self.assertEqual(
                        command[:4],
                        ["dprint", "fmt" if write else "check", "--config", configuration],
                    )
                    self.assertIn("./README.md", command)
                    self.assertNotIn("./CHANGELOG.md", command)
                    self.assertNotIn("./vendor/README.md", command)
            (self.root / configuration).unlink()
        with patch.object(quality, "run") as run:
            self.assertEqual(quality.check(self.root, languages=["data"]), 0)
        run.assert_not_called()

    def test_default_policy_uses_packaged_file_or_canonical_source(self):
        script = self.write("sdk_tooling/quality.py")
        source = self.write(".dprint.json", "{}\n")
        with patch.object(quality, "__file__", str(script)):
            self.assertEqual(quality._default_policy("dprint.json"), source)
            packaged = self.write("sdk_tooling/policies/dprint.json", "{}\n")
            self.assertEqual(quality._default_policy("dprint.json"), packaged)

    def test_data_with_a_tool_pin_uses_packaged_default_without_nested_discovery(self):
        self.write("mise.toml", '[tools]\ndprint = "0.65.0"\n')
        self.write("README.md", "# SDK\n")
        self.write("CHANGELOG.md")
        self.write("vendor/README.md")
        with (
            patch.object(quality._DevelopmentTools, "require", return_value="dprint"),
            patch.object(quality, "run") as run,
        ):
            quality.check(self.root, languages=["data"])
            run.assert_called_once_with(
                self.root,
                [
                    "dprint",
                    "check",
                    "--config",
                    quality._default_policy("dprint.json"),
                    "--config-discovery=false",
                    "./README.md",
                    "./mise.toml",
                ],
            )

    def test_no_data_files_do_not_probe_the_formatter(self):
        with (
            patch.object(quality._DevelopmentTools, "require") as require,
            patch.object(quality, "run") as run,
        ):
            quality.check(self.root, languages=["data"])
            require.assert_not_called()
            run.assert_not_called()

    def test_swiftlint_uses_matching_policy_with_strict_first_party_inputs(self):
        self.write("Source.swift", "import Foundation\n")
        for local in (False, True):
            config = quality._default_policy("swiftlint.yml")
            if local:
                config = self.write(".swiftlint.yml", "only_rules: [duplicate_imports]\n")
            with (
                self.subTest(local=local),
                patch.object(quality.sys, "platform", "darwin"),
                patch.object(quality._DevelopmentTools, "require", return_value="swiftlint"),
                patch.object(quality, "run") as run,
            ):
                quality.check(self.root, languages=["swift"])
                invocation = run.call_args_list[1]
                self.assertEqual(
                    invocation.args[1],
                    [
                        "swiftlint",
                        "lint",
                        "--strict",
                        "--quiet",
                        "--disable-sourcekit",
                        "--config",
                        str(config),
                        "--use-script-input-files",
                    ],
                )
                self.assertEqual(invocation.kwargs["env"]["SCRIPT_INPUT_FILE_COUNT"], "1")
                self.assertEqual(
                    invocation.kwargs["env"]["SCRIPT_INPUT_FILE_0"], str(self.root / "Source.swift")
                )

    @unittest.skipIf(os.name == "nt", "Shell files are not checked on Windows")
    def test_shell_without_local_config_is_linted_without_a_formatter(self):
        self.write("mise.toml", '[tools]\nshellcheck = "0.11.0"\n')
        self.write("tools/check.sh", "exit 0\n")
        with (
            patch.object(
                quality._DevelopmentTools, "require", return_value="shellcheck"
            ) as require,
            patch.object(quality, "run") as run,
        ):
            quality.check(self.root, languages=["shell"])
            require.assert_called_once_with("shellcheck")
            self.assertEqual(
                [call.args[1] for call in run.call_args_list],
                [["bash", "-n", "./tools/check.sh"], ["shellcheck", "./tools/check.sh"]],
            )
            run.reset_mock()
            quality.check(self.root, write=True, languages=["shell"])
            run.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Shell files are not checked on Windows")
    def test_shell_with_local_config_still_requires_a_pinned_formatter(self):
        self.write("mise.toml", "[tools]\n")
        self.write(".dprint.json", "{}\n")
        with (
            patch.object(quality.shutil, "which", return_value="/host/dprint"),
            patch.object(quality, "run") as run,
        ):
            self.assertEqual(quality.check(self.root, languages=["shell"]), 0)
            self.write("tools/check.sh", "exit 0\n")
            with self.assertRaisesRegex(RuntimeError, r"add dprint to .*/mise\.toml"):
                quality.check(self.root, languages=["shell"])
            run.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Shell files are not checked on Windows")
    def test_shell_check_and_format_keep_their_own_source_scope(self):
        script = "./tools/check.sh"
        configuration = ".config/dprint.jsonc"
        self.write(configuration, "{}\n")
        self.write("tools/check.sh", "exit 0\n")
        self.write("vendor/check.sh", "bad syntax\n")
        self.write("README.md", "# README\n")
        for write, include_data in product((False, True), repeat=2):
            languages = ["data", "shell"] if include_data else ["shell"]
            data_paths = ["./" + configuration, "./README.md"] if include_data else []
            with (
                self.subTest(write=write, languages=languages),
                patch.object(quality._DevelopmentTools, "require", side_effect=lambda name: name),
                patch.object(quality, "run") as run,
            ):
                quality.check(self.root, write=write, languages=languages)
                commands = [
                    [
                        "dprint",
                        "fmt" if write else "check",
                        "--config",
                        configuration,
                        *data_paths,
                        script,
                    ]
                ]
                if not write:
                    commands.extend([["bash", "-n", script], ["shellcheck", script]])
                self.assertEqual([call.args[1] for call in run.call_args_list], commands)

    def test_unused_check_failure_is_propagated_without_running_formatter(self):
        self.write("-example.py", "unused = 1\n")
        error = subprocess.CalledProcessError(1, ["ruff", "check"])
        with (
            patch.object(quality._DevelopmentTools, "require", return_value="ruff"),
            patch.object(quality, "run", side_effect=error) as run,
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                quality.check(self.root, languages=["python"])
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[1][-1], "./-example.py")

    def test_format_operation_does_not_remove_imports_or_run_the_product(self):
        self.write("source.py", "import os\n")
        with (
            patch.object(quality._DevelopmentTools, "require", return_value="ruff"),
            patch.object(quality, "run") as run,
        ):
            quality.check(self.root, write=True, languages=["python"])
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[1], ["ruff", "format", "./source.py"])

    def test_unused_rust_dependency_fails_check_but_is_never_removed_by_format(self):
        self.write("Cargo.toml", "[workspace]\nmembers = []\n")
        self.write("bindings/web/rust/Cargo.toml", "[workspace]\nmembers = []\n")
        failure = subprocess.CalledProcessError(1, ["cargo-machete"])

        def command(root, arguments):
            if arguments[0] == "cargo-machete":
                raise failure

        with (
            patch.object(quality._DevelopmentTools, "require", return_value="cargo-machete"),
            patch.object(quality, "run", side_effect=command) as run,
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                quality.check(self.root, languages=["rust"])
            self.assertEqual(run.call_count, 3)
            self.assertEqual(run.call_args.args[1], ["cargo-machete", self.root])
            run.reset_mock()
            quality.check(self.root, languages=["rust"], write=True)
            self.assertEqual(run.call_count, 2)
            self.assertTrue(
                all(call.args[1][:2] == ["cargo", "fmt"] for call in run.call_args_list)
            )


class ManifestQualityTests(QualityFixture):
    def manifest(self, files=None, *, data=None, document=None, name=".navi-ci-source-files.json"):
        if data is None:
            document = document if document is not None else {"version": 1, "files": files}
            data = (json.dumps(document, separators=(",", ":")) + "\n").encode()
        path = self.root / name
        path.write_bytes(data)
        os.environ.update(
            VM_RUNNER_SOURCE_FILES=str(path),
            VM_RUNNER_SOURCE_FILES_SHA256=hashlib.sha256(data).hexdigest(),
        )
        return path

    def test_gitless_snapshot_checks_selected_actual_bytes_and_preserves_exclusions(self):
        files = [
            "Artifacts/header.h",
            "Sources/Build/Policy.swift",
            "Sources/Core/resource.json",
            "Sources/Core/usage.md",
            "Sources/Target/main.py",
            "ThirdParty/license.py",
            "ignored-but-tracked.py",
            "tools/build",
            "tools/new 日本語.py",
        ]
        for name in files:
            self.write(name)
        self.write(".gitignore", "*.py\n")
        self.write("not-captured.py")
        self.manifest(files)
        with patch.object(quality.subprocess, "check_output") as git:
            self.assertEqual(
                quality.source_files(self.root),
                [
                    name
                    for name in files
                    if name
                    not in {
                        "Artifacts/header.h",
                        "ThirdParty/license.py",
                    }
                ],
            )
            git.assert_not_called()
        self.assertFalse((self.root / ".git").exists())

    def test_manifest_format_and_later_checks_read_changed_selected_files(self):
        source = self.write("source.py", "before\n")
        manifest = self.manifest(["source.py"])
        original = manifest.read_bytes()

        def format_source(root, arguments):
            self.assertEqual(arguments, ["ruff", "format", "./source.py"])
            source.write_text("after\n")

        with (
            patch.object(quality._DevelopmentTools, "require", return_value="ruff"),
            patch.object(quality, "run", side_effect=format_source),
        ):
            self.assertEqual(quality.check(self.root, write=True, languages=["python"]), 0)
        self.write("later.py")
        self.assertEqual(quality.source_files(self.root), ["source.py"])
        self.assertEqual(source.read_text(), "after\n")
        self.assertEqual(manifest.read_bytes(), original)

    def test_gitless_workflow_check_passes_selected_config_and_pinned_linters(self):
        self.write(".github/workflows/ci.yml", "jobs: {}\n")
        self.write(
            "mise.toml",
            '[tools]\njactionlint = "2.6.0"\nshellcheck = "0.11.0"\nruff = "0.17.3"\n',
        )
        executables = {
            name: str(self.root / "tool directory" / name)
            for name in ("jactionlint", "shellcheck", "ruff")
        }
        for extensions in [("yaml",), ("yml",), ("yaml", "yml")]:
            with self.subTest(extensions=extensions):
                configs = [".github/jactionlint." + extension for extension in extensions]
                for config in configs:
                    self.write(config, 'self-hosted-runner:\n  labels: ["navi-ci"]\n')
                self.manifest(sorted([*configs, ".github/workflows/ci.yml", "mise.toml"]))
                with (
                    patch.object(
                        quality,
                        "resolve_tool",
                        side_effect=lambda root, name, pin: executables[name],
                    ),
                    patch.object(quality, "run") as run,
                ):
                    self.assertEqual(quality.check(self.root, languages=["data"]), 0)
                    run.assert_called_once_with(
                        self.root,
                        [
                            executables["jactionlint"],
                            "--profile=correctness",
                            "--no-online",
                            "--config-file",
                            self.root / configs[0],
                            f"--shellcheck={executables['shellcheck']}",
                            f"--ruff={executables['ruff']}",
                            "--pyflakes=",
                            "./.github/workflows/ci.yml",
                        ],
                    )
        self.assertFalse((self.root / ".git").exists())

    def test_manifest_check_propagates_an_actual_command_failure(self):
        self.write("source.py")
        self.write("check", "raise SystemExit(7)\n")
        self.manifest(["source.py"])
        with patch.object(quality._DevelopmentTools, "require", return_value=sys.executable):
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                quality.check(self.root, languages=["python"])
        self.assertEqual(raised.exception.returncode, 7)

    def test_manifest_parent_alias_checks_current_selected_bytes(self):
        source = self.write("source.py", "before\n")
        manifest = self.manifest(["source.py"])
        alias = self.root / "workspace-alias"
        symlink_or_skip(self, alias, self.root, target_is_directory=True)
        os.environ["VM_RUNNER_SOURCE_FILES"] = str(alias / manifest.name)
        self.assertEqual(quality.source_files(self.root), ["source.py"])
        source.write_text("after\n")
        for operation in ["check", "format"]:
            self.write(
                operation,
                "from pathlib import Path\nimport sys\n"
                "assert Path(sys.argv[-1]).read_text() == 'after\\n'\n",
            )
        with patch.object(quality._DevelopmentTools, "require", return_value=sys.executable):
            self.assertEqual(quality.check(self.root, languages=["python"]), 0)

    def test_manifest_uses_the_supplied_filename(self):
        self.write("source.py")
        self.manifest(["source.py"], name="selected source.json")
        self.assertEqual(quality.source_files(self.root), ["source.py"])
        self.manifest(["SELECTED SOURCE.JSON"], name="selected source.json")
        with self.assertRaisesRegex(ValueError, "Unsafe source selection name"):
            quality.source_files(self.root)

    def test_manifest_environment_and_hash_fail_without_git_fallback(self):
        self.write("source.py")
        for remove, value in [
            ("VM_RUNNER_SOURCE_FILES", None),
            ("VM_RUNNER_SOURCE_FILES_SHA256", None),
            ("VM_RUNNER_SOURCE_FILES_SHA256", "0" * 64),
            ("VM_RUNNER_SOURCE_FILES_SHA256", "not-a-hash"),
            ("VM_RUNNER_SOURCE_FILES", ""),
        ]:
            with self.subTest(environment=remove, value=value):
                self.manifest(["source.py"])
                if value is None:
                    del os.environ[remove]
                else:
                    os.environ[remove] = value
                with patch.object(quality.subprocess, "check_output") as git:
                    with self.assertRaises(ValueError):
                        quality.source_files(self.root)
                    git.assert_not_called()

    def test_invalid_manifest_documents_and_names_fail(self):
        for document in [
            {"version": True, "files": ["source.py"]},
            {"version": 2, "files": ["source.py"]},
            {"version": 1, "files": []},
            {"version": 1, "files": "source.py"},
            {"version": 1, "files": [1]},
            {"version": 1, "files": ["source.py", "source.py"]},
            {"version": 1, "files": ["z.py", "a.py"]},
            {"version": 1, "files": ["source.py"], "extra": True},
            [],
        ]:
            with self.subTest(document=document):
                self.manifest(document=document)
                with self.assertRaisesRegex(
                    ValueError, "Invalid source selection manifest|sorted and unique"
                ):
                    quality.source_files(self.root)
        for name in [
            "",
            ".",
            "./source.py",
            "../source.py",
            "/source.py",
            "a//b.py",
            "a/./b.py",
            "a/../b.py",
            "a/",
            "a\\b.py",
            "C:source.py",
            "C:/source.py",
            "a\n.py",
            "a\x00.py",
            ".navi-ci-source-files.json",
            ".NAVI-CI-SOURCE-FILES.JSON",
        ]:
            with self.subTest(name=name):
                self.manifest([name])
                with self.assertRaisesRegex(ValueError, "Unsafe source selection name"):
                    quality.source_files(self.root)
        self.manifest(data=b"not JSON")
        with self.assertRaises(ValueError):
            quality.source_files(self.root)
        self.manifest([f"source-{index:06}.py" for index in range(100001)])
        with self.assertRaisesRegex(ValueError, "Invalid source selection manifest"):
            quality.source_files(self.root)
        self.manifest(data=json.dumps({"version": 1, "files": ["source.py"]}).encode("utf-16"))
        with self.assertRaises(UnicodeDecodeError):
            quality.source_files(self.root)

    def test_manifest_size_path_and_selected_missing_files_fail(self):
        self.write("source.py")
        manifest = self.manifest(data=b" " * (16 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(ValueError, "bound"):
            quality.source_files(self.root)
        self.manifest(["source.py"])
        for path in [
            str(manifest.relative_to(self.root)),
            str(self.root / "other.json"),
            str(self.root.parent / manifest.name),
            str(self.root) + "/./" + manifest.name,
            str(self.root) + "/sub/../" + manifest.name,
            str(self.root) + "//" + manifest.name,
            str(self.root) + "/\n" + manifest.name,
        ]:
            with self.subTest(path=path):
                os.environ["VM_RUNNER_SOURCE_FILES"] = path
                with self.assertRaisesRegex(ValueError, "ordinary workspace manifest"):
                    quality.source_files(self.root)
        self.manifest(["missing.py"])
        with self.assertRaisesRegex(ValueError, "missing or not an ordinary"):
            quality.source_files(self.root)
        (self.root / "directory.py").mkdir()
        self.manifest(["directory.py"])
        with self.assertRaisesRegex(ValueError, "missing or not an ordinary"):
            quality.source_files(self.root)

    def test_linked_manifest_or_first_party_input_is_rejected_but_artifacts_are_excluded(self):
        target = self.write("target/original.py")
        manifest = self.manifest(["source.py"])
        saved = self.root / "selection.json"
        manifest.rename(saved)
        symlink_or_skip(self, manifest, saved)
        with self.assertRaisesRegex(ValueError, "ordinary workspace manifest"):
            quality.source_files(self.root)
        manifest.unlink()
        (self.root / "source.py").symlink_to(target)
        self.manifest(["source.py"])
        with self.assertRaisesRegex(ValueError, "ordinary first-party"):
            quality.source_files(self.root)
        (self.root / "Sources").symlink_to(target.parent, target_is_directory=True)
        self.manifest(["Sources/original.py"])
        with self.assertRaisesRegex(ValueError, "ordinary first-party"):
            quality.source_files(self.root)
        (self.root / "Artifacts").mkdir()
        (self.root / "Artifacts/header.h").symlink_to(target)
        self.manifest(["Artifacts/header.h"])
        self.assertEqual(quality.source_files(self.root), [])
