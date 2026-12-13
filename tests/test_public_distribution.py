"""Exercise the public CLI against an unrelated checkout."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sdk_tooling import distribution

CLI = Path(__file__).resolve().parents[1] / "ci/run_sdk_tooling.py"


class PublicDistributionTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(work) / "Independent Example"
        self.root.mkdir()
        self.manifest = self.root / "sdk-tooling.toml"
        self.host = distribution.HOSTS[sys.platform]
        self.cli = CLI

    def invoke(self, *arguments, env=None):
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                self.cli,
                "distribution",
                *arguments,
                "--root",
                self.root,
            ],
            cwd=self.root.parent,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_external_check_preserves_literal_argument_and_disposable_output(self):
        commands = [
            [
                "python",
                "verify.py",
                "{temp}/output name",
                "$literal",
                " one argument ",
                "{tooling}/sdk_tooling/adapters.py",
            ]
        ]
        self.manifest.write_text(
            f"[distribution.{self.host}]\ncommands = {json.dumps(commands)}\n",
            encoding="utf-8",
        )
        (self.root / "verify.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "from sdk_tooling import adapters\n"
            "result = Path(sys.argv[1])\n"
            "result.write_text(sys.argv[2])\n"
            "assert result.name == 'output name' and result.read_text() == '$literal'\n"
            "assert sys.argv[3] == ' one argument '\n"
            "assert Path(sys.argv[4]).samefile(adapters.__file__)\n"
            "print(result)\n",
            encoding="utf-8",
        )
        plan = self.invoke("plan")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertEqual(json.loads(plan.stdout), {self.host: commands})
        checked = self.invoke("check")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        output = Path(checked.stdout.splitlines()[-1])
        self.assertEqual(output.name, "output name")
        self.assertFalse(output.parent.exists())

    @unittest.skipUnless(
        os.name == "posix" and shutil.which("make", path=os.defpath), "Needs POSIX Make"
    )
    def test_external_make_uses_the_selected_cli_and_respects_overrides(self):
        tooling = self.root.parent / "Tooling's $ source"
        shutil.copytree(
            CLI.parents[1] / "sdk_tooling",
            tooling / "sdk_tooling",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        self.cli = tooling / "ci" / CLI.name
        self.cli.parent.mkdir()
        shutil.copyfile(CLI, self.cli)
        (self.root / "Makefile").write_text(
            "SDK_TOOLING ?= false\ncheck:\n\t@$(SDK_TOOLING) distribution plan\n",
            encoding="utf-8",
        )
        env = dict(os.environ, PATH=os.defpath)
        env.pop("SDK_TOOLING", None)
        for declared, override, expected in (
            (["make", "check"], None, f'"{self.host}":'),
            (["sh", "-c", "make check"], None, f'"{self.host}":'),
            (["make", "check"], "echo environment-cli", "environment-cli distribution plan"),
            (["sh", "-c", "make check"], "echo wrapper-cli", "wrapper-cli distribution plan"),
            (
                ["make", "check", "SDK_TOOLING=echo explicit-cli"],
                None,
                "explicit-cli distribution plan",
            ),
        ):
            with self.subTest(override=override, declared=declared):
                self.manifest.write_text(
                    f"[distribution.{self.host}]\ncommands = {json.dumps([declared])}\n",
                    encoding="utf-8",
                )
                child_env = env if override is None else dict(env, SDK_TOOLING=override)
                check = self.invoke("check", env=child_env)
                self.assertEqual(check.returncode, 0, check.stderr)
                self.assertIn(expected, check.stdout)

    def test_fully_empty_and_unknown_platform_plans_are_rejected(self):
        for declaration in (
            "[distribution]\n",
            '[distribution.nonesuch]\ncommands = [["check"]]\n',
        ):
            with self.subTest(declaration=declaration):
                self.manifest.write_text(declaration, encoding="utf-8")
                plan = self.invoke("plan")
                self.assertNotEqual(plan.returncode, 0)
                self.assertIn(
                    "Declare distribution commands under macos or windows or linux", plan.stderr
                )

    def test_retired_package_plan_fails_before_running_commands(self):
        (self.root / "verify.py").write_text("raise AssertionError('must not run')\n")
        self.manifest.write_text(
            f'[distribution.{self.host}]\ncommands = [["python", "verify.py"]]\n'
            '[distribution.nuget]\npack = "../pack.py"\n'
        )
        checked = self.invoke("check")
        self.assertNotEqual(checked.returncode, 0)
        self.assertIn(
            "Declare distribution commands under macos or windows or linux", checked.stderr
        )
        self.assertNotIn("must not run", checked.stderr)
