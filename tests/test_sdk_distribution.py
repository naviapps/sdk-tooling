"""Check the SDK-owned distribution plan, source identity and credential boundaries."""

import builtins
import hashlib
import io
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

from ci import producer_tooling
from sdk_tooling.distribution import load_plan, run_nuget_packer, validate_package_names
from tests.git_fixtures import fixture_git

SCRIPT = Path(__file__).resolve().parents[1] / "ci/check_distribution.py"
DISPATCH = runpy.run_path(str(SCRIPT))


class DistributionTests(unittest.TestCase):
    def distribution_plan(self, content):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable)
            (root / "sdk-tooling.toml").write_text(dedent(content), encoding="utf-8")
            return DISPATCH["distribution_plan"](root)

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
            commands = [["dotnet", "run", "--project", "Windows Fixture.csproj"]]
            """
        )
        self.assertEqual(
            plan,
            {
                "macos": [
                    ["cargo", "fetch", "--locked"],
                    ["python", "checks/consumer.py", "--artifacts", "{temp}/sdk artifacts"],
                ],
                "windows": [["dotnet", "run", "--project", "Windows Fixture.csproj"]],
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
            self.assertEqual(DISPATCH["distribution_plan"](source), expected)

            config.write_text('[distribution.macos]\ncommands = [["make", ""]]', encoding="utf-8")
            for parse in (load_plan, DISPATCH["distribution_plan"]):
                with self.assertRaisesRegex(ValueError, "argv arrays"):
                    parse(source)

    def test_combined_nuget_plan_requires_both_producers_and_checkout_owned_files(self):
        with tempfile.TemporaryDirectory() as disposable:
            source = Path(disposable).resolve()
            config = source / "sdk-tooling.toml"
            plan = dedent(
                """
                [distribution.macos]
                commands = [["make", "check-distribution"]]
                [distribution.windows]
                commands = [["sdk-tooling", "windows", "distribution/check.py"]]
                [distribution.nuget]
                pack = "distribution/pack.py"
                """
            )
            config.write_text(plan, encoding="utf-8")
            parse = DISPATCH["distribution_plan"]
            pack = source / "distribution/pack.py"
            pack.parent.mkdir()
            pack.touch()
            with self.assertRaisesRegex(ValueError, "require both platforms"):
                parse(source)
            (source / "global.json").touch()
            plan += "\n[native]\n"
            config.write_text(plan, encoding="utf-8")
            self.assertEqual(parse(source)["nuget"], {"pack": "distribution/pack.py"})
            config.write_text(
                plan.replace("distribution/pack.py", "distribution/../pack.py"), encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "ordinary file"):
                parse(source)
            config.write_text(
                plan.replace("distribution/pack.py", "./distribution/pack.py"), encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "nuget.pack"):
                parse(source)
            pack.rename(source / "pack.py")
            config.write_text(plan.replace("distribution/pack.py", "pack.py"), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "nuget.pack"):
                parse(source)
            config.write_text('[distribution.nuget]\npack = "pack.py"\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Declare distribution commands"):
                parse(source)
            config.write_text(plan.replace('pack = "distribution/pack.py"', "native = true"))
            self.assertEqual(parse(source)["nuget"], {"native": True})

    def test_only_combined_nuget_defers_macos_until_the_windows_build(self):
        with tempfile.TemporaryDirectory() as disposable:
            source = Path(disposable).resolve()
            (source / "global.json").touch()
            (source / "sdk-tooling.toml").write_text("[native]\n", encoding="utf-8")
            pin = "b" * 40
            normal = {"macos": [["make", "check-distribution"]], "windows": [["dotnet", "test"]]}
            workflow_plan = DISPATCH["workflow_plan"]
            plan = workflow_plan(source, normal, pin)
            self.assertEqual(
                plan,
                {
                    "platforms": '["macos", "windows"]',
                    "linux": "false",
                    "revision": pin,
                    "dotnet": "true",
                    "xcframeworks": "true",
                    "nuget": "false",
                    "windows-cbindgen": "",
                    "windows-rust": "",
                },
            )
            with self.assertRaisesRegex(ValueError, "requires a combined NuGet"):
                workflow_plan(source, normal, pin, windows_on_arm=True)
            linux = {"linux": [["make", "check"]]}
            self.assertEqual(json.loads(workflow_plan(source, linux, pin)["platforms"]), [])
            combined = normal | linux | {"nuget": {"native": True}}
            plan = workflow_plan(source, combined, pin, windows_on_arm=True)
            self.assertEqual(json.loads(plan["platforms"]), ["windows"])
            self.assertEqual(plan["linux"], "true")
            self.assertEqual(plan["nuget"], "true")

    def test_hosted_windows_distribution_exposes_only_an_exact_cbindgen_pin(self):
        with tempfile.TemporaryDirectory() as disposable:
            source = Path(disposable).resolve()
            hosted = {"windows": [["sdk-tooling", "windows", "-m", "distribution.verify_windows"]]}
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

    def test_macos_distribution_packs_after_regenerating_native_artifacts(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable).resolve()
            source, tooling = root / "sdk", root / "tooling"
            source.mkdir()
            (source / "sdk-tooling.toml").write_text("[native]\n", encoding="utf-8")
            launcher = tooling / "ci" / "run_sdk_tooling.py"
            launcher.parent.mkdir(parents=True)
            launcher.touch()
            framework, package = root / "framework", root / "package"
            dotnet = root / "dotnet-x64/dotnet"
            native_dotnet = root / "dotnet-arm64/dotnet"
            environment = {"MISE_DISABLE_TOOLS": "python,rust"}
            log = []

            def execute(source, platform, plan, env, tooling, *, xcframework_output):
                self.assertEqual(xcframework_output, framework)
                self.assertEqual(platform, "macos")
                self.assertEqual(env["DOTNET_BIN"], str(native_dotnet))
                self.assertEqual(env["MISE_DISABLE_TOOLS"], "python,rust,dotnet")
                log.append("rebuild")

            def macos_x64_environment(checkout, env, selected):
                self.assertEqual(checkout, source)
                self.assertEqual(selected, dotnet)
                self.assertEqual(env["MISE_DISABLE_TOOLS"], "python,rust")
                return {"DOTNET_BIN": str(dotnet)}

            def check_dotnet_version(_source, env, *, macos_rid):
                log.append(macos_rid)
                return dict(env, DOTNET_BIN=str(native_dotnet))

            def pack(checkout, env, cli, output, *, macos_x64_env):
                self.assertEqual(checkout, source)
                self.assertEqual(cli[-1], str(launcher))
                self.assertEqual(output, package)
                self.assertEqual(env["DOTNET_BIN"], str(native_dotnet))
                self.assertEqual(env["MISE_DISABLE_TOOLS"], "python,rust,dotnet")
                self.assertEqual(macos_x64_env, {"DOTNET_BIN": str(dotnet)})
                log.append("pack")
                return "b" * 64

            main = DISPATCH["main"]
            with (
                patch("pathlib.Path.cwd", return_value=source),
                patch.object(producer_tooling, "tooling_revision", return_value="c" * 40),
                patch.dict(
                    main.__globals__,
                    verify_checkout=lambda *_args, **_kwargs: log.append("verify"),
                    child_environment=lambda _: environment.copy(),
                    distribution_plan=lambda _: {
                        "macos": [],
                        "nuget": {"pack": "distribution/pack.py"},
                    },
                    execute=execute,
                    check_dotnet_version=check_dotnet_version,
                    macos_x64_environment=macos_x64_environment,
                    pack_combined_nuget=pack,
                    write_output=lambda **values: log.append(values),
                ),
                patch.dict(os.environ, GITHUB_OUTPUT="fixture"),
            ):
                arguments = [
                    "macos",
                    "window-management",
                    "a" * 40,
                    "--tooling-repository",
                    "example-org/sdk-tooling",
                    "--tooling",
                    str(tooling),
                    "--xcframework-output",
                    str(framework),
                    "--nuget-artifact",
                    str(package),
                    "--macos-x64-dotnet",
                    str(dotnet),
                ]
                main(arguments)
                self.assertEqual(
                    log,
                    ["verify", "verify", "osx-arm64", "rebuild", "pack", {"sha256": "b" * 64}],
                )
                log.clear()
                with (
                    patch.dict(
                        main.__globals__,
                        macos_x64_environment=Mock(side_effect=ValueError("Rejected x64 SDK")),
                    ),
                    self.assertRaisesRegex(ValueError, "Rejected x64 SDK"),
                ):
                    main(arguments)
                self.assertEqual(log, ["verify", "verify", "osx-arm64"])

    def test_combined_nuget_keeps_packages_identical_across_hosts(self):
        for dependencies in ((), ("A.First.0.1.0.nupkg", "B.Second.0.1.0.nupkg")):
            with (
                self.subTest(dependencies=dependencies),
                tempfile.TemporaryDirectory() as work,
            ):
                self.verify_combined_feed(Path(work).resolve(), dependencies)

    def verify_combined_feed(self, work, dependencies):
        source = work / "checkout"
        builds = source / ".native-build/packages"
        builds.mkdir(parents=True)
        (source / "mise.toml").touch()
        output = work / "accepted"
        primary = "Z.Sdk.0.1.0.nupkg"
        pack, consume = DISPATCH["pack_combined_nuget"], DISPATCH["consume_package"]
        cli = ("verified-tooling",)
        x64_env = {"DOTNET_BIN": "/opt/dotnet-x64/dotnet"}
        calls, hosts, producer_reads = [], [], []

        def observe(opener):
            def open_file(path, mode="r", *args, **kwargs):
                if mode == "rb" and isinstance(path, (str, os.PathLike)):
                    package = Path(path)
                    if package.parent == builds and package.suffix == ".nupkg":
                        producer_reads.append(package.name)
                return opener(path, mode, *args, **kwargs)

            return open_file

        def publish(path, data, *, rid="win-x64"):
            path.write_bytes(data)
            path.with_suffix(".nupkg.json").write_text(
                json.dumps(
                    {
                        "package": path.name,
                        "runtimes": ["osx-arm64", "osx-x64", rid],
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                ),
                encoding="utf-8",
            )

        def run(checkout, env, *argv):
            self.assertEqual(checkout, source)
            if argv[:3] == ("mise", "exec", "--"):
                self.assertEqual(env, {})
                self.assertEqual(
                    argv[3:-1],
                    (
                        *cli,
                        "distribution",
                        "pack-nuget",
                        "--runtime",
                        "osx-arm64",
                        "--runtime",
                        "osx-x64",
                        "--runtime",
                        "win-x64",
                        "--result",
                    ),
                )
                names = (primary, *reversed(dependencies))
                for name in names:
                    publish(builds / name, name.encode("ascii"))
                Path(argv[-1]).write_text("\n".join(names) + "\n", encoding="utf-8")
                return
            self.assertEqual(argv[:2], (*cli, "nuget-consumer"))
            package = Path(argv[2])
            self.assertEqual(package.name, primary)
            self.assertEqual(package.read_bytes(), primary.encode("ascii"))
            paths = [package.parent / "dependencies" / name for name in dependencies]
            flags = tuple(argument for path in paths for argument in ("--dependency", str(path)))
            self.assertEqual(argv[3 : 3 + len(flags)], flags)
            self.assertEqual(
                [path.read_bytes() for path in paths],
                [name.encode("ascii") for name in dependencies],
            )
            calls.append((env, argv[3 + len(flags) :]))

        with (
            patch.dict(pack.__globals__, run=run, require_windows_host=hosts.append),
            patch.object(io, "open", observe(io.open)),
            patch.object(builtins, "open", observe(builtins.open)),
        ):
            checksum = pack(source, {}, cli, output, macos_x64_env=x64_env)
            self.assertEqual(producer_reads, [primary, *dependencies])
            for host in ("x64", "arm64"):
                self.assertEqual(
                    consume(source, {}, cli, output, expected=checksum, windows_host=host),
                    checksum,
                )
            self.assertEqual(hosts, ["x64", "arm64"])
            self.assertEqual(
                calls,
                [({}, ()), (x64_env, ()), *[({}, ("--windows-architecture", "x64"))] * 2],
            )
            members = {primary, f"{primary}.json"}
            if dependencies:
                members.add("dependencies")
            self.assertEqual({path.name for path in output.iterdir()}, members)

            candidate = (
                output / "dependencies" / dependencies[0] if dependencies else output / primary
            )
            original = candidate.read_bytes()
            publish(candidate, b"replacement package with a replacement receipt")
            with self.assertRaisesRegex(ValueError, "accepted digest"):
                consume(source, {}, cli, output, expected=checksum)
            publish(candidate, original, rid="win-arm64")
            with self.assertRaisesRegex(ValueError, "accepted receipt"):
                consume(source, {}, cli, output, expected=checksum)
            publish(candidate, original)
            receipt = candidate.with_suffix(".nupkg.json")
            receipt.write_bytes(receipt.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, "accepted digest"):
                consume(source, {}, cli, output, expected=checksum)
            publish(candidate, original)

            extra = candidate.with_suffix(".tmp")
            extra.touch()
            with self.assertRaisesRegex(ValueError, "unexpected or missing members"):
                consume(source, {}, cli, output, expected=checksum)
            extra.unlink()

            calls.clear()

            def mutate(_, env, *_args):
                calls.append(env)
                publish(candidate, b"replacement during the independent test")

            with (
                patch.dict(pack.__globals__, run=mutate),
                self.assertRaisesRegex(ValueError, "changed during consumer acceptance"),
            ):
                consume(source, {}, cli, output, expected=checksum, macos_x64_env=x64_env)
            self.assertEqual(calls, [{}])

    def test_combined_nuget_rejects_ambiguous_or_nonportable_packer_output(self):
        for names in (
            [],
            ["Example.nupkg", "example.nupkg"],
            ["Example.nupkg", ""],
            [".nupkg"],
            ["../Example.nupkg"],
            ["subdir/Example.nupkg"],
            [r"subdir\Example.nupkg"],
            ["Example.nupkg "],
            ["Example.nupkg\r"],
            ["NUL.1.0.nupkg"],
        ):
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "ordinary"):
                validate_package_names(names)

    def test_nuget_packer_verifies_its_result_without_following_a_replaced_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            stage = root / "stage"
            stage.mkdir()
            result = stage / "result"
            other = root / "other"
            other.mkdir()
            (other / result.name).write_text("Example.nupkg\n")

            def replace_parent(*arguments):
                self.assertEqual(arguments, ("--runtime", "win-x64", "--result", str(result)))
                stage.rmdir()
                try:
                    stage.symlink_to(other, target_is_directory=True)
                except OSError as error:
                    self.skipTest(f"Directory symlinks unavailable: {error}")

            with self.assertRaisesRegex(ValueError, "nonempty package result file"):
                run_nuget_packer(replace_parent, ["win-x64"], result)

    def test_macos_x64_consumer_checks_the_exact_host_version_and_rid(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            dotnet = root / "x64/dotnet"
            dotnet.parent.mkdir()
            dotnet.touch()
            (root / "global.json").write_text(
                '{"sdk":{"version":"10.0.403","rollForward":"disable"}}', encoding="utf-8"
            )
            select = DISPATCH["macos_x64_environment"]
            architecture = "x64"
            version = "10.0.403"
            projects = []

            def evaluate(command, *, cwd, env, text):
                self.assertEqual(command[:2], [str(dotnet), "msbuild"])
                self.assertEqual(cwd, root)
                self.assertEqual(env["DOTNET_ROOT"], str(dotnet.parent))
                self.assertEqual(env["DOTNET_ROOT_X64"], str(dotnet.parent))
                self.assertEqual(env["DOTNET_HOST_PATH"], str(dotnet))
                self.assertTrue(text)
                self.assertIn("-noAutoResponse", command)
                self.assertIn(
                    "-getProperty:NETCoreSdkVersion,NETCoreSdkPortableRuntimeIdentifier", command
                )
                project = Path(command[2])
                self.assertFalse(project.resolve().is_relative_to(root))
                self.assertIn("Microsoft.NETCoreSdk.BundledVersions.props", project.read_text())
                projects.append(project)
                return json.dumps(
                    {
                        "Properties": {
                            "NETCoreSdkVersion": version,
                            "NETCoreSdkPortableRuntimeIdentifier": f"osx-{architecture}",
                        }
                    }
                )

            with (
                patch.object(sys, "platform", "darwin"),
                patch.dict(
                    select.__globals__,
                    run=lambda *_args, **_kwargs: self.fail("Unexpected extra .NET query"),
                ),
                patch.object(subprocess, "check_output", side_effect=evaluate),
            ):
                env = select(root, {"DOTNET_BIN": "/arm64/dotnet", "DOTNET_ROOT": "/arm64"}, dotnet)
                self.assertEqual(env["DOTNET_BIN"], str(dotnet))
                architecture = "arm64"
                with self.assertRaisesRegex(ValueError, "must report osx-x64"):
                    select(root, {}, dotnet)
                architecture = "unknown"
                with self.assertRaisesRegex(ValueError, "macOS arm64 or x64 .NET SDK"):
                    select(root, {}, dotnet)
                architecture = "x64"
                version = "10.0.404"
                with self.assertRaisesRegex(ValueError, "exact .NET version"):
                    select(root, {}, dotnet)
            self.assertEqual(len(projects), 4)
            self.assertTrue(all(not project.parent.exists() for project in projects))

    def test_windows_consumer_refuses_an_unexpected_runner_architecture(self):
        require = DISPATCH["require_windows_host"]
        for expected, actual, other in (("arm64", "ARM64", "x64"), ("x64", "AMD64", "arm64")):
            with (
                self.subTest(expected=expected),
                patch.object(sys, "platform", "win32"),
                patch.dict(require.__globals__, machine=lambda: actual),
            ):
                require(expected)
                with self.assertRaisesRegex(ValueError, f"Windows {other} worker"):
                    require(other)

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
            tooling = root / "pinned tooling"
            runner = tooling / "ci/run_sdk_tooling.py"
            runner.parent.mkdir(parents=True)
            runner.touch()
            output = root / "generated archive"
            env = {"GITHUB_SHA": "a" * 40}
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
                        if stdout == subprocess.PIPE:
                            return json.dumps(plan)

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
            runner = root / "tooling/ci/run_sdk_tooling.py"
            runner.parent.mkdir(parents=True)
            runner.touch()
            plan = {"macos": [["sdk-tooling", "xcframework", "--ensure"]]}
            execute = DISPATCH["execute"]
            cli = (sys.executable, "-I", "-B", str(runner))
            output = root / "archive"
            revision = "a" * 40
            with patch.dict(execute.__globals__) as globals_:
                run = globals_["run"] = Mock(side_effect=[json.dumps(plan), None, None])
                execute(
                    root,
                    "macos",
                    plan,
                    {"GITHUB_SHA": revision},
                    runner.parent.parent,
                    xcframework_output=output,
                )
            self.assertEqual(
                [call.args[2:] for call in run.call_args_list],
                [
                    (*cli, "distribution", "plan"),
                    (*cli, "distribution", "check", "--platform", "macos"),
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

    def test_legacy_pin_requires_the_exact_mise_task(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable)
            repository = "example-org/verification-tools"
            config = root / "mise.toml"
            prefix = f"uvx --from git+https://github.com/{repository}.git@"
            suffix = " sdk-tooling"
            revision = "b" * 40

            def write(location):
                config.write_text(
                    f"[tasks.sdk-tooling]\nrun = {json.dumps(location)}\n", encoding="utf-8"
                )

            with self.assertRaisesRegex(ValueError, "mise.toml"):
                producer_tooling.tooling_revision(root, repository)
            write(prefix + revision + suffix)
            self.assertEqual(producer_tooling.tooling_revision(root, repository), revision)
            for location in (
                prefix + "main" + suffix,
                prefix + revision + "&token=override" + suffix,
                prefix.replace(repository, "example-org/other") + revision + suffix,
                prefix + revision + " another-cli",
            ):
                with self.subTest(location=location):
                    write(location)
                    with self.assertRaises(ValueError):
                        producer_tooling.tooling_revision(root, repository)

    def test_explicit_producer_pin_does_not_require_mise_or_fall_back_when_invalid(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable)
            repository = "example-org/verification-tools"
            revision = "c" * 40
            config = root / "sdk-tooling.toml"
            config.write_text(
                f'[tooling]\nrevision = "{revision}"\n[distribution.linux]\n'
                'commands = [["make", "check"]]\n',
                encoding="utf-8",
            )
            self.assertEqual(producer_tooling.tooling_revision(root, repository), revision)
            self.assertEqual(DISPATCH["distribution_plan"](root), {"linux": [["make", "check"]]})
            (root / "mise.toml").write_text(
                f'[tasks.sdk-tooling]\nrun = "uvx --from git+https://github.com/{repository}.git@'
                f'{revision} sdk-tooling"\n',
                encoding="utf-8",
            )
            config.write_text('[tooling]\nrevision = "main"\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "full lowercase Git SHA"):
                producer_tooling.tooling_revision(root, repository)

    def test_producer_revision_must_belong_to_the_fixed_workflow_history(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable)
            sdk = root / "sdk"
            sdk.mkdir()
            checkout = root / "tooling"
            checkout.mkdir()
            git = partial(fixture_git, checkout)
            git("init", "--quiet", "--initial-branch=main")
            git("commit", "--quiet", "--allow-empty", "-m", "Public producer")
            producer = git("rev-parse", "HEAD")
            git("switch", "--quiet", "-c", "other")
            git("commit", "--quiet", "--allow-empty", "-m", "Different branch")
            other = git("rev-parse", "HEAD")
            git("switch", "--quiet", "main")
            git("commit", "--quiet", "--allow-empty", "-m", "Current workflow")

            config = sdk / "sdk-tooling.toml"
            config.write_text(f'[tooling]\nrevision = "{other}"\n', encoding="utf-8")
            with self.assertRaises(subprocess.CalledProcessError):
                producer_tooling.select_workflow_ancestor(sdk, checkout, "example-org/tooling")
            self.assertEqual(git("branch", "--show-current"), "main")
            config.write_text(f'[tooling]\nrevision = "{producer}"\n', encoding="utf-8")
            producer_tooling.select_workflow_ancestor(sdk, checkout, "example-org/tooling")
            self.assertEqual(git("rev-parse", "HEAD"), producer)
            self.assertEqual(git("branch", "--show-current"), "")

    def test_windows_dotnet_is_optional_and_uses_the_project_pin(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            has_pin = DISPATCH["has_dotnet_pin"]
            self.assertFalse(has_pin(source))
            settings = source / "global.json"
            settings.write_text(
                '{"sdk":{"version":"10.0.403","rollForward":"disable"}}',
                encoding="utf-8",
            )
            self.assertTrue(has_pin(source))
            settings.unlink()
            settings.mkdir()
            with self.assertRaisesRegex(ValueError, "ordinary file inside the checkout"):
                has_pin(source)

    def test_distribution_checks_exact_dotnet_before_selecting_it(self):
        check_version = DISPATCH["check_dotnet_version"]
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary).resolve()
            settings = source / "global.json"
            dotnet = str(source / "selected dotnet")
            env = {"PATH": "owned"}
            calls = []

            def run(root, environment, *args, stdout):
                calls.append((root, environment, args, stdout))
                return "10.0.403\r\n"

            with patch.dict(check_version.__globals__, run=run):
                settings.write_text('{"sdk":{"version":"10.0.403","rollForward":"latestPatch"}}')
                with self.assertRaisesRegex(ValueError, "rollForward=disable"):
                    check_version(source, env, dotnet=dotnet)
                self.assertEqual(calls, [])

                settings.write_text('{"sdk":{"version":"10.0.404","rollForward":"disable"}}')
                with self.assertRaisesRegex(ValueError, "Install the SDK's exact .NET version"):
                    check_version(source, env, dotnet=dotnet)
                settings.write_text('{"sdk":{"version":"10.0.403","rollForward":"disable"}}')
                self.assertEqual(
                    check_version(source, env, dotnet=dotnet), env | {"DOTNET_BIN": dotnet}
                )
                self.assertEqual(calls, [(source, env, (dotnet, "--version"), subprocess.PIPE)] * 2)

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
