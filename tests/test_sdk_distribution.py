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

from sdk_tooling.distribution import load_plan, run_nuget_packer, validate_package_names
from tests.git_fixtures import fixture_git

SCRIPT = Path(__file__).resolve().parents[1] / "ci/check_distribution.py"
DISPATCH = runpy.run_path(str(SCRIPT))


class DistributionTests(unittest.TestCase):
    def distribution_plan(self, content, *, filename="sdk-distribution.toml"):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable)
            (root / filename).write_text(dedent(content), encoding="utf-8")
            return DISPATCH["distribution_plan"](root)

    def test_distribution_plan_uses_the_projects_commands(self):
        plan = self.distribution_plan(
            """
            [macos]
            commands = [
              ["cargo", "fetch", "--locked"],
              ["python", "checks/consumer.py", "--artifacts", "{temp}/sdk artifacts"],
            ]

            [windows]
            commands = [["dotnet", "run", "--project", "Windows Fixture.csproj"]]
            """
        )
        self.assertEqual(
            plan["macos"],
            [
                ["cargo", "fetch", "--locked"],
                ["python", "checks/consumer.py", "--artifacts", "{temp}/sdk artifacts"],
            ],
        )
        self.assertEqual(
            plan["windows"],
            [["dotnet", "run", "--project", "Windows Fixture.csproj"]],
        )

    def test_distribution_plan_uses_the_distribution_table_from_the_unified_manifest(self):
        plan = self.distribution_plan(
            """
            [checks.swift]
            inputs = ["Package.swift"]

            [distribution.macos]
            commands = [["make", "check-distribution"]]
            """,
            filename="sdk-tooling.toml",
        )
        self.assertEqual(plan, {"macos": [["make", "check-distribution"]]})

    def test_distribution_plan_accepts_a_project_with_only_one_platform(self):
        for platform in ("macos", "windows"):
            with self.subTest(platform=platform):
                plan = self.distribution_plan(f'[{platform}]\ncommands = [["make", "check"]]')
                self.assertEqual(set(plan), {platform})

    def test_distribution_plan_rejects_unknown_settings_and_invalid_commands(self):
        plans = (
            "",
            '[linux]\ncommands = [["make", "check"]]',
            '[macos]\ncommands = [["make", "check"]]\nrunner = "custom"',
            "[macos]",
            '[macos]\ncommands = "make check"',
            '[macos]\ncommands = ["make", "check"]',
            "[macos]\ncommands = []",
            "[macos]\ncommands = [[]]",
            '[macos]\ncommands = [["", "check"]]',
            '[macos]\ncommands = [["make", 1]]',
            '[macos]\ncommands = [["make", "first\\nsecond"]]',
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
            config = source / "sdk-distribution.toml"
            plan = dedent(
                """
                [macos]
                commands = [["make", "check-distribution"]]
                [windows]
                commands = [["sdk-tooling", "windows", "distribution/check.py"]]
                [nuget]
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
            (source / "native.toml").touch()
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
            config.write_text('[nuget]\npack = "pack.py"\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Declare distribution commands"):
                parse(source)
            config.write_text(plan.replace('pack = "distribution/pack.py"', "native = true"))
            self.assertEqual(parse(source)["nuget"], {"native": True})

    def test_only_combined_nuget_defers_macos_until_the_windows_build(self):
        with tempfile.TemporaryDirectory() as disposable:
            source = Path(disposable).resolve()
            (source / "global.json").touch()
            (source / "native.toml").touch()
            pin = "b" * 40
            normal = {"macos": [["make", "check-distribution"]], "windows": [["dotnet", "test"]]}
            workflow_plan = DISPATCH["workflow_plan"]
            plan = workflow_plan(source, normal, pin)
            self.assertEqual(
                plan,
                {
                    "platforms": '["macos", "windows"]',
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
            combined = normal | {"nuget": {"native": True}}
            plan = workflow_plan(source, combined, pin, windows_on_arm=True)
            self.assertEqual(json.loads(plan["platforms"]), ["windows"])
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
            (source / "native.toml").touch()
            launcher = tooling / "ci" / "run_sdk_tooling.py"
            launcher.parent.mkdir(parents=True)
            launcher.touch()
            framework, package = root / "framework", root / "package"
            dotnet = root / "dotnet-x64/dotnet"
            native_dotnet = root / "dotnet-arm64/dotnet"
            environment = {"MISE_DISABLE_TOOLS": "python,rust"}
            log = []

            def execute(source, platform, commands, env, temp, tooling, *, xcframework_output):
                self.assertTrue(temp.is_dir())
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

            def pack(source, env, cli, packaging, output, *, macos_x64_env):
                self.assertEqual(packaging, {"pack": "distribution/pack.py"})
                self.assertEqual(output, package)
                self.assertEqual(env["DOTNET_BIN"], str(native_dotnet))
                self.assertEqual(env["MISE_DISABLE_TOOLS"], "python,rust,dotnet")
                self.assertEqual(macos_x64_env, {"DOTNET_BIN": str(dotnet)})
                log.append("pack")
                return "b" * 64

            main = DISPATCH["main"]
            with (
                patch("pathlib.Path.cwd", return_value=source),
                patch.dict(
                    main.__globals__,
                    verify_checkout=lambda *_args, **_kwargs: log.append("verify"),
                    child_environment=lambda _: environment.copy(),
                    tooling_revision=lambda *_: "c" * 40,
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
        script = "distribution/pack.py"
        for packaging, command, dependencies in (
            ({"native": True}, ("distribution", "pack-nuget"), ()),
            ({"pack": script}, ("python", script), ()),
            (
                {"pack": script},
                ("python", script),
                ("A.First.0.1.0.nupkg", "B.Second.0.1.0.nupkg"),
            ),
        ):
            with (
                self.subTest(packaging=packaging, dependencies=dependencies),
                tempfile.TemporaryDirectory() as work,
            ):
                self.verify_combined_feed(Path(work).resolve(), packaging, command, dependencies)

    def verify_combined_feed(self, work, packaging, command, dependencies):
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
                        *command,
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
            checksum = pack(source, {}, cli, packaging, output, macos_x64_env=x64_env)
            self.assertEqual(producer_reads, [primary, *dependencies])
            if not dependencies:
                self.assertEqual(checksum, hashlib.sha256(primary.encode("ascii")).hexdigest())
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

    def test_windows_commands_use_literal_arguments_and_share_one_scratch_directory(self):
        revision = "a" * 40
        with tempfile.TemporaryDirectory(prefix="distribution test ") as directory:
            root = Path(directory).resolve()
            temp = root / "scratch files {tooling}"
            temp.mkdir()
            tooling = root / "shared tools"
            script = tooling / "ci/run_sdk_tooling.py"
            script.parent.mkdir(parents=True)
            script.write_text(
                dedent(
                    """
                    import json
                    import os
                    import sys
                    import tempfile
                    from pathlib import Path

                    mode, output, tooling, argument = sys.argv[1:]
                    path = Path(output)
                    details = {
                        "tooling": tooling,
                        "arg": argument,
                        "source": os.environ["GITHUB_SHA"],
                        "temp": str(path.parent),
                        "child_temp_root": str(Path(tempfile.gettempdir()).resolve()),
                        "credential": "GH_TOKEN" in os.environ,
                    }
                    if mode == "write":
                        path.write_text(json.dumps(details), encoding="utf-8")
                    else:
                        assert json.loads(path.read_text(encoding="utf-8")) == details
                    """
                ),
                encoding="utf-8",
            )
            arguments = ["{temp}/result.json", "{tooling}", "one argument with spaces & $HOME"]
            commands = [
                ["sdk-tooling", "write", *arguments],
                ["python", "-B", "{tooling}/ci/run_sdk_tooling.py", "verify", *arguments],
            ]
            with patch.dict(
                os.environ,
                {"GH_TOKEN": "unrelated token", "RUNNER_TEMP": str(root), "TMPDIR": str(temp)},
            ):
                env = DISPATCH["child_environment"](revision)
                DISPATCH["execute"](root, "windows", commands, env, temp, tooling)
            self.assertEqual(
                json.loads((temp / "result.json").read_text(encoding="utf-8")),
                {
                    "tooling": str(tooling),
                    "arg": arguments[-1],
                    "source": revision,
                    "temp": str(temp),
                    "child_temp_root": str(root),
                    "credential": False,
                },
            )

    def test_macos_commands_use_the_pinned_cli_and_leave_explicit_make_arguments_intact(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable)
            (root / "mise.toml").touch()
            launcher = root / "shared $tooling's path" / "ci/run_sdk_tooling.py"
            launcher.parent.mkdir(parents=True)
            launcher.touch()
            commands = [
                ["sdk-tooling", "docs"],
                ["make", "check-distribution"],
                ["mise", "run", "check-web-distribution", "--", "SDK_TOOLING=explicit command"],
            ]
            env = {"PATH": "fixture path"}
            execute = DISPATCH["execute"]
            with patch.dict(execute.__globals__) as globals_:
                invocations = []

                def run(source, environment, *command):
                    self.assertEqual(source, root)
                    invocations.append((environment, command))

                globals_["run"] = run
                execute(root, "macos", commands, env, root, launcher.parents[1])

            prefix = ("mise", "exec", "--")
            self.assertEqual(
                [command for _, command in invocations],
                [
                    ("mise", "trust", "mise.toml"),
                    ("mise", "install"),
                    (
                        *prefix,
                        sys.executable,
                        "-I",
                        "-B",
                        str(launcher),
                        "docs",
                    ),
                    (*prefix, "make", "check-distribution"),
                    (
                        *prefix,
                        "mise",
                        "run",
                        "check-web-distribution",
                        "--",
                        "SDK_TOOLING=explicit command",
                    ),
                ],
            )
            self.assertEqual([environment for environment, _ in invocations[:2]], [env] * 2)
            for environment, _ in invocations[2:]:
                self.assertIn("shared $$tooling", environment["SDK_TOOLING"])

    def test_missing_distribution_launchers_fail_before_running_commands(self):
        with tempfile.TemporaryDirectory() as disposable, patch.object(subprocess, "run") as run:
            root = Path(disposable).resolve()
            execute = DISPATCH["execute"]
            with self.assertRaisesRegex(ValueError, "must provide ci/run_sdk_tooling.py"):
                execute(root, "windows", [], {}, root, root / "tooling")
            launcher = root / "ci/run_sdk_tooling.py"
            launcher.parent.mkdir()
            launcher.touch()
            with (
                patch.dict(execute.__globals__, __file__=str(root / "dispatcher/ci/check.py")),
                self.assertRaisesRegex(
                    ValueError, "ordinary file inside the checkout: ci/run_sdk_tooling.py"
                ),
            ):
                execute(root, "macos", [["make"]], {}, root, root, xcframework_output=root / "out")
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
                DISPATCH["execute"](root, "windows", [], {}, root, tooling)

    def test_native_generation_runs_only_for_macos_with_a_regular_declaration(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable).resolve()
            select = DISPATCH["builds_xcframeworks"]
            self.assertFalse(select(root, "macos"))
            specification = root / "native.toml"
            specification.touch()
            self.assertTrue(select(root, "macos"))
            self.assertFalse(select(root, "windows"))
            specification.unlink()
            specification.mkdir()
            with self.assertRaisesRegex(ValueError, "ordinary native.toml"):
                select(root, "macos")

    def test_native_generation_requires_a_native_table_in_the_unified_manifest(self):
        with tempfile.TemporaryDirectory() as disposable:
            root = Path(disposable).resolve()
            select = DISPATCH["builds_xcframeworks"]
            manifest = root / "sdk-tooling.toml"
            manifest.write_text('[distribution.macos]\ncommands = [["make", "check"]]\n')
            self.assertFalse(select(root, "macos"))
            with manifest.open("a") as output:
                output.write("\n[native]\n")
            self.assertTrue(select(root, "macos"))
            self.assertFalse(select(root, "windows"))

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
                    plan = ([fetch] if fetch_in_plan else []) + [installed]
                    invocations = []

                    def run(checkout, environment, *command):
                        self.assertEqual(checkout, source)
                        self.assertEqual(environment["GITHUB_SHA"], env["GITHUB_SHA"])
                        invocations.append(command)

                    globals_["run"] = run
                    execute(
                        source,
                        "macos",
                        plan,
                        env,
                        root,
                        tooling,
                        xcframework_output=output,
                    )
                    pinned_cli = (sys.executable, "-I", "-B", str(runner))
                    expected = [
                        tuple(installed),
                        ("rustup", "target", "add", "aarch64-apple-darwin", "x86_64-apple-darwin"),
                    ]
                    if fetch_in_plan:
                        expected.insert(0, tuple(fetch))
                    else:
                        expected.append(tuple(fetch))
                    self.assertEqual(
                        invocations,
                        [
                            *expected,
                            (*pinned_cli, "xcframework"),
                            ("make", "test"),
                            (*pinned_cli, "swift-consumer", "--distribution"),
                            (
                                sys.executable,
                                "-I",
                                "-B",
                                str(SCRIPT.with_name("run_sdk_tooling.py")),
                                "xcframework-archive",
                                "--output",
                                str(output),
                                "--revision",
                                env["GITHUB_SHA"],
                                "--producer",
                                str(tooling),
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

    def test_pin_requires_the_exact_mise_task(self):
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
                DISPATCH["tooling_revision"](root, repository)
            write(prefix + revision + suffix)
            self.assertEqual(DISPATCH["tooling_revision"](root, repository), revision)
            for location in (
                prefix + "main" + suffix,
                prefix + revision + "&token=override" + suffix,
                prefix.replace(repository, "example-org/other") + revision + suffix,
                prefix + revision + " another-cli",
            ):
                with self.subTest(location=location):
                    write(location)
                    with self.assertRaises(ValueError):
                        DISPATCH["tooling_revision"](root, repository)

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
