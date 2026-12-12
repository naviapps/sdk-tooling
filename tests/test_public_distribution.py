"""Exercise the public CLI against an unrelated checkout."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from sdk_tooling import distribution

CLI = Path(__file__).resolve().parents[1] / "ci/run_sdk_tooling.py"


class PublicDistributionTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(work) / "Independent Example"
        self.root.mkdir()
        self.manifest = self.root / "release.toml"
        self.host = distribution.HOSTS[sys.platform]
        self.cli = CLI

    def invoke(self, *arguments, use_default_manifest=False, env=None):
        override = (
            [] if use_default_manifest else ["--manifest", self.manifest.relative_to(self.root)]
        )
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
                *override,
            ],
            cwd=self.root.parent,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_distribution_reads_default_and_explicit_checkout_manifests(self):
        commands = [["make", "check-distribution"]]
        for name, section in (
            ("sdk-distribution.toml", self.host),
            ("sdk-tooling.toml", f"distribution.{self.host}"),
        ):
            self.manifest = self.root / name
            self.manifest.write_text(f"[{section}]\ncommands = {json.dumps(commands)}\n")
            for use_default_manifest in (True, False):
                with self.subTest(name=name, use_default_manifest=use_default_manifest):
                    plan = self.invoke("plan", use_default_manifest=use_default_manifest)
                    self.assertEqual(plan.returncode, 0, plan.stderr)
                    self.assertEqual(json.loads(plan.stdout), {self.host: commands})
            self.manifest.unlink()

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
        self.manifest = self.root / "settings" / "release.toml"
        self.manifest.parent.mkdir()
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
        self.manifest = self.root / "sdk-tooling.toml"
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
                check = self.invoke("check", use_default_manifest=True, env=child_env)
                self.assertEqual(check.returncode, 0, check.stderr)
                self.assertIn(expected, check.stdout)

    def test_external_packer_runs_without_a_platform_check(self):
        self.manifest = self.root / "sdk-tooling.toml"
        self.manifest.write_text('[distribution.nuget]\npack = "pack.py"\n', encoding="utf-8")
        (self.root / "pack.py").write_text(
            "import argparse\nfrom pathlib import Path\nfrom zipfile import ZipFile\n"
            "parser = argparse.ArgumentParser()\n"
            "parser.add_argument('--runtime', action='append', required=True)\n"
            "parser.add_argument('--package-source', action='append', default=[])\n"
            "parser.add_argument('--result', type=Path, required=True)\n"
            "args = parser.parse_args()\n"
            "with ZipFile('Example.1.0.0.nupkg', 'x') as package:\n"
            "    package.writestr('runtimes.txt', '\\n'.join(args.runtime))\n"
            "    package.writestr('sources.txt', '\\n'.join(args.package_source))\n"
            "args.result.write_text('Example.1.0.0.nupkg', encoding='utf-8')\n",
            encoding="utf-8",
        )
        plan = self.invoke("plan", use_default_manifest=True)
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertEqual(json.loads(plan.stdout), {"nuget": {"pack": "pack.py"}})
        checked = self.invoke("check", use_default_manifest=True)
        self.assertNotEqual(checked.returncode, 0)
        self.assertIn(f"No distribution commands declared for {self.host}", checked.stderr)
        self.manifest = self.manifest.rename(self.root / "packaging.toml")
        packed = self.invoke(
            "pack-nuget",
            "--runtime",
            "win-x64",
            "--package-source",
            "feed α with spaces",
            "--result",
            "package name.txt",
        )
        self.assertEqual(packed.returncode, 0, packed.stderr)
        result = (self.root.parent / "package name.txt").read_text(encoding="utf-8")
        with ZipFile(self.root / result) as archive:
            self.assertEqual(archive.read("runtimes.txt"), b"win-x64")
            self.assertEqual(archive.read("sources.txt"), "feed α with spaces".encode("utf-8"))

    def test_external_packer_requires_a_nonempty_requested_result(self):
        self.manifest.write_text('[nuget]\npack = "pack.py"\n', encoding="utf-8")
        for index, content in enumerate((None, " \n\t")):
            with self.subTest(content=content):
                (self.root / "pack.py").write_text(
                    "import sys\nfrom pathlib import Path\n"
                    f"content = {content!r}\n"
                    "if content is not None:\n"
                    "    Path(sys.argv[-1]).write_text(content, encoding='utf-8')\n",
                    encoding="utf-8",
                )
                result = self.root.parent / f"package names {index}.txt"
                invocation = self.invoke("pack-nuget", "--runtime", "win-x64", "--result", result)
                self.assertNotEqual(invocation.returncode, 0)
                self.assertIn("nonempty package result file", invocation.stderr)

    def test_native_packer_uses_the_declared_package_id(self):
        self.manifest.write_text("[nuget]\nnative = true\n", encoding="utf-8")
        (self.root / "mise.toml").touch()
        (self.root / "sdk-tooling.toml").write_text(
            '[checks.nuget]\npackage_id = "Example.Core"\n', encoding="utf-8"
        )
        plan = self.invoke("plan")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertEqual(json.loads(plan.stdout), {"nuget": {"native": True}})
        build = self.invoke("pack-nuget", "--runtime", "win-x64")
        self.assertNotEqual(build.returncode, 0)
        self.assertIn("bindings/dotnet/src/Example.Core/Example.Core.csproj", build.stderr)
        self.assertFalse((self.root / ".native-build").exists())

    def test_combined_native_packer_preserves_an_accepted_package_on_partial_request(self):
        self.manifest.write_text("[nuget]\nnative = true\nrequire_all = true\n", encoding="utf-8")
        (self.root / "mise.toml").touch()
        (self.root / "sdk-tooling.toml").write_text(
            '[checks.nuget]\npackage_id = "Example.Core"\n', encoding="utf-8"
        )
        archive = self.root / ".native-build/packages/Example.Core.1.0.0.nupkg"
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b"accepted combined package")
        invocation = self.invoke("pack-nuget", "--runtime", "win-x64", "--result", "failure.txt")
        self.assertNotEqual(invocation.returncode, 0)
        self.assertIn("Select all package runtimes", invocation.stderr)
        self.assertEqual(archive.read_bytes(), b"accepted combined package")
        self.assertFalse((self.root.parent / "failure.txt").exists())

    def test_packer_does_not_start_without_a_new_result_destination(self):
        self.manifest.write_text('[nuget]\npack = "pack.py"\n', encoding="utf-8")
        marker = self.root / "started"
        (self.root / "pack.py").write_text(
            "from pathlib import Path\nPath('started').touch()\n", encoding="utf-8"
        )
        parent_file = self.root / "file"
        parent_file.write_text("existing data", encoding="utf-8")
        for result in (self.root / "missing" / "package.txt", parent_file / "package.txt"):
            with self.subTest(result=result):
                marker.unlink(missing_ok=True)
                invocation = self.invoke("pack-nuget", "--runtime", "win-x64", "--result", result)
                self.assertNotEqual(invocation.returncode, 0)
                self.assertFalse(marker.exists())
        self.assertEqual(parent_file.read_text(encoding="utf-8"), "existing data")

    def test_local_result_rejects_a_nonportable_package_name(self):
        self.manifest.write_text('[nuget]\npack = "pack.py"\n', encoding="utf-8")
        (self.root / "pack.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "Path(sys.argv[-1]).write_text('NUL.1.0.nupkg', encoding='utf-8')\n",
            encoding="utf-8",
        )
        result = self.root.parent / "package names.txt"
        invocation = self.invoke("pack-nuget", "--runtime", "win-x64", "--result", result)
        self.assertNotEqual(invocation.returncode, 0)
        self.assertIn("ordinary NuGet package names", invocation.stderr)

    def test_fully_empty_and_unknown_platform_plans_are_rejected(self):
        for declaration in ("", '[nonesuch]\ncommands = [["check"]]\n'):
            with self.subTest(declaration=declaration):
                self.manifest.write_text(declaration, encoding="utf-8")
                plan = self.invoke("plan")
                self.assertNotEqual(plan.returncode, 0)
                self.assertIn(
                    "Declare distribution commands under macos or windows or linux", plan.stderr
                )

    def test_alternate_unified_manifest_rejects_a_non_table_or_mixed_declarations(self):
        for declaration, message in (
            ('distribution = "invalid"\n', "Declare [distribution] in release.toml"),
            ("[distribution]\n[windows]\n", "Unknown release.toml section: windows"),
        ):
            with self.subTest(declaration=declaration):
                self.manifest.write_text(declaration, encoding="utf-8")
                plan = self.invoke("plan")
                self.assertNotEqual(plan.returncode, 0)
                self.assertIn(message, plan.stderr)

    def test_outside_packer_fails_before_any_command_runs(self):
        outside = self.root.parent / "pack.py"
        outside.write_text("raise AssertionError('must not run')\n")
        self.manifest.write_text(
            f'[{self.host}]\ncommands = [["python", "../pack.py"]]\n[nuget]\npack = "../pack.py"\n'
        )
        checked = self.invoke("check")
        self.assertNotEqual(checked.returncode, 0)
        self.assertIn("inside the checkout", checked.stderr)
        self.assertNotIn("must not run", checked.stderr)
