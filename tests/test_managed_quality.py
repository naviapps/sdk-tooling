"""Managed semantic gates with evaluated references and injected commands."""

import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from sdk_tooling import artifacts, binding_checks, nuget, windows
from sdk_tooling import dotnet as dotnet_tools
from sdk_tooling.consumers import nuget as nuget_consumer
from tests.filesystem_fixtures import write_pe


class ManagedQualityTests(unittest.TestCase):
    def test_exact_sdk_version_requires_roll_forward_disabled(self):
        path = self.root / "global.json"
        for selection in (
            {},
            {"version": "10.0.403"},
            {"version": "10.0.x", "rollForward": "disable"},
        ):
            with self.subTest(selection=selection):
                path.write_text(json.dumps({"sdk": selection}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "exact .NET SDK version"):
                    dotnet_tools.pinned_sdk_version(self.root)
        path.write_text(
            '{"sdk":{"version":"10.0.403","rollForward":"disable"}}',
            encoding="utf-8",
        )
        self.assertEqual(dotnet_tools.pinned_sdk_version(self.root), "10.0.403")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="managed-quality-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "Entry.csproj"
        self.library = self.root / "selected core/Library.csproj"
        self.env = {"PATH": "owned-tools", "configuration": "Debug", "NATIVE_LIBRARY": "owned"}
        self.managed_options = dict(env=self.env, cwd=self.root, runner=self.runner)
        self.calls = []
        self.references = {self.project: [self.library, self.library]}
        self.failure = None
        self.override = None
        self.workspace_warning = False
        self.reference_metadata = {}
        self.output_properties = {}
        guard = patch.object(
            subprocess, "run", side_effect=AssertionError("Inject external commands")
        )
        guard.start()
        self.addCleanup(guard.stop)

    def check_binding(self, *arguments):
        binding_checks.check_dotnet(
            project=self.project,
            nuget_config=self.root / "NuGet.Config",
            framework=self.root / "Native.framework/Native",
            library_name="native",
            windows_root=self.root / "windows",
            work_parent=self.root / "work",
            cwd=self.root,
            argv=arguments,
        )

    def consumer_package(self, source):
        package = self.root / "Fixture.1.0.0.nupkg"
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr(
                "Fixture.nuspec",
                "<package><metadata><id>Fixture</id><version>1.0.0</version></metadata></package>",
            )
        fixture = self.root / "Program.cs"
        fixture.write_text(source, encoding="utf-8")
        return package, fixture

    @contextmanager
    def windows_sdk(self, machine, architecture, version="10.0.403", *, probes=1):
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(windows, "host_architecture", return_value=machine),
            patch.object(
                subprocess,
                "check_output",
                side_effect=[f"Host:\n  Architecture: {architecture}\n", version] * probes,
            ) as probe,
        ):
            yield probe

    def run_restored_project(self):
        dotnet_tools.run_managed(
            "dotnet",
            self.project,
            no_restore=True,
            verify_style=True,
            **self.managed_options,
        )

    def runner(self, argv, **options):
        self.calls.append((argv, options))
        self.assertTrue(options["check"])
        self.assertNotIn("shell", options)
        if self.failure and self.failure(argv):
            raise subprocess.CalledProcessError(2, argv)
        output = ""
        if argv[1] == "msbuild":
            names = next(value for value in argv if value.startswith("-getProperty:"))
            selected = {name: options["env"][name] for name in names.split(":", 1)[1].split(",")}
            if self.override:
                selected.update(self.override)
            output = json.dumps(
                {
                    "Properties": selected,
                    "Items": {
                        "ProjectReference": [
                            {"FullPath": str(path), **self.reference_metadata}
                            for path in self.references.get(Path(argv[2]), [])
                        ]
                    },
                }
            )
        elif argv[1] == "format" and self.workspace_warning:
            output = "Warnings were encountered while loading the workspace."
        elif argv[1] == "build" and any(value.startswith("-target:Build") for value in argv):
            response = {"Properties": self.output_properties}
            if any(value.startswith("-getItem:") for value in argv):
                response["Items"] = {"Output": [{"Identity": "Fixture.dll"}]}
            output = json.dumps(response)
        return subprocess.CompletedProcess(argv, 0, stdout=output, stderr="")

    def test_run_verifies_selected_graph_after_restore_and_preserves_runtime_arguments(self):
        properties = {
            "CoreProject": str(self.library),
            "NativeRid": "win-arm64",
            "UseSharedCompilation": "false",
        }
        original = dict(properties)
        dotnet_tools.run_managed(
            "owned-dotnet",
            self.project,
            nuget_config=self.root / "NuGet.Config",
            sources=(self.root / "local feed",),
            runtime="win-arm64",
            configuration="Checked",
            properties=properties,
            arguments=("--fixture", "literal & fixture"),
            verify_style=True,
            **self.managed_options,
        )
        self.assertEqual(
            [argv[1] for argv, _ in self.calls],
            ["restore", "msbuild", "format", "msbuild", "format", "run"],
        )
        self.assertEqual(
            [argv[3] for argv, _ in self.calls if argv[1] == "format"],
            [str(self.project), str(self.library)],
        )
        restore, run = self.calls[0][0], self.calls[-1][0]
        self.assertIn(str(self.root / "local feed"), restore)
        self.assertIn("-p:Configuration=Checked", restore)
        self.assertIn("--no-restore", run)
        self.assertEqual(run[-3:], ["--", "--fixture", "literal & fixture"])
        for name, value in {**properties, "RuntimeIdentifier": "win-arm64"}.items():
            self.assertIn(f"-p:{name}={value}", restore)
            self.assertIn(f"-p:{name}={value}", run)
        for argv, options in self.calls[1:-1]:
            self.assertEqual(options["cwd"], self.root)
            self.assertEqual(options["env"]["Configuration"], "Checked")
            self.assertNotIn("configuration", options["env"])
            self.assertEqual(options["env"]["RuntimeIdentifier"], "win-arm64")
            self.assertEqual(options["env"]["CoreProject"], str(self.library))
            self.assertEqual(options["env"]["NativeRid"], "win-arm64")
            if argv[1] == "format":
                self.assertEqual(argv[2], "style")
                self.assertIn("--no-restore", argv)
                self.assertIn("--verify-no-changes", argv)
                self.assertEqual(argv[argv.index("--severity") + 1], "info")
        self.assertEqual(properties, original)
        self.assertEqual(self.env["configuration"], "Debug")
        self.assertEqual(self.calls[-1][1]["env"], self.env)

    def test_managed_commands_pass_literal_msbuild_values(self):
        config = self.root / "build, settings" / "NuGet.Config"
        feed = self.root / "feed, %2C"
        dotnet_tools.run_managed(
            "owned-dotnet",
            self.project,
            nuget_config=config,
            sources=(feed,),
            properties={"DefineConstants": "FIRST;SECOND", "Fixture": feed},
            **self.managed_options,
        )
        restore, run = (argv for argv, _ in self.calls)
        self.assertIn(str(self.root / "build%2C settings" / "NuGet.Config"), restore)
        self.assertIn(str(self.root / "feed%2C %252C"), restore)
        for argv in (restore, run):
            self.assertIn("-p:DefineConstants=FIRST%3BSECOND", argv)
            self.assertIn(f"-p:Fixture={self.root / 'feed%2C %252C'}", argv)

    def test_explicit_restore_uses_the_build_configuration_without_style_verification(self):
        for command, operation, options in (
            ("run", dotnet_tools.run_managed, {}),
            ("build", dotnet_tools.build_managed, {}),
            ("pack", dotnet_tools.pack_project, {"output": self.root / "pack"}),
        ):
            with self.subTest(command=command):
                self.calls.clear()
                operation(
                    "dotnet",
                    self.project,
                    nuget_config=self.root / "NuGet.Config",
                    configuration="Checked",
                    **self.managed_options,
                    **options,
                )
                restore, consume = (argv for argv, _ in self.calls)
                self.assertEqual(restore[1], "restore")
                self.assertIn("-p:Configuration=Checked", restore)
                self.assertEqual(consume[1], command)
                self.assertEqual(consume[consume.index("--configuration") + 1], "Checked")
                self.assertIn("--no-restore", consume)

    def test_referenced_library_diagnostic_prevents_entry_execution_or_build(self):
        for operation in (dotnet_tools.run_managed, dotnet_tools.build_managed):
            self.calls.clear()
            self.failure = lambda argv: argv[1:4] == ["format", "style", str(self.library)]
            with (
                self.subTest(operation=operation.__name__),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                operation(
                    "dotnet",
                    self.project,
                    verify_style=True,
                    **self.managed_options,
                )
            self.assertEqual(self.calls[0][0][1], "restore")
            self.assertEqual(self.calls[-1][0][1:4], ["format", "style", str(self.library)])
            self.assertFalse(any(argv[1] in {"run", "build"} for argv, _ in self.calls))

    def test_restore_failure_prevents_semantic_evaluation(self):
        self.failure = lambda argv: argv[1] == "restore"
        with self.assertRaises(subprocess.CalledProcessError):
            dotnet_tools.run_managed(
                "dotnet",
                self.project,
                verify_style=True,
                **self.managed_options,
            )
        self.assertEqual(len(self.calls), 1)

    def test_solution_build_checks_explicit_roots_and_shared_projects_once(self):
        solution = self.root / "SDK.slnx"
        second = self.root / "Other entry.csproj"
        for root in (self.project, second):
            root.touch()
        self.references[second] = [self.library]
        for configuration in ("Checked", "Release"):
            with self.subTest(configuration=configuration):
                self.calls.clear()
                dotnet_tools.build_managed(
                    "dotnet",
                    solution,
                    configuration=configuration,
                    properties={"UseSharedCompilation": "false"},
                    style_projects=(self.project.name, second, self.project),
                    **self.managed_options,
                )
                restore, *checks, build = self.calls
                self.assertEqual(restore[0][:3], ["dotnet", "restore", str(solution)])
                self.assertIn(f"-p:Configuration={configuration}", restore[0])
                self.assertEqual([argv[1] for argv, _ in checks], ["msbuild", "format"] * 3)
                self.assertEqual(
                    [argv[3] for argv, _ in checks if argv[1] == "format"],
                    [str(self.project), str(second), str(self.library)],
                )
                for _, options in checks:
                    self.assertEqual(options["env"]["Configuration"], configuration)
                    self.assertEqual(options["env"]["UseSharedCompilation"], "false")
                self.assertEqual(
                    build[0][:5],
                    ["dotnet", "build", str(solution), "--configuration", configuration],
                )
                self.assertIn("--no-restore", build[0])

    def test_solution_build_rejects_invalid_explicit_style_selection_before_restore(self):
        solution = self.root / "SDK.slnx"
        solution.touch()
        for roots in ((), self.project, str(self.project), (None,), (self.project,), (solution,)):
            with self.subTest(roots=roots), self.assertRaisesRegex(ValueError, "style_projects"):
                dotnet_tools.build_managed(
                    "dotnet",
                    solution,
                    style_projects=roots,
                    **self.managed_options,
                )
        self.assertEqual(self.calls, [])

    def test_batch_style_checks_only_a_simple_solution_matching_the_evaluated_graph(self):
        solution = self.root / "SDK.slnx"
        self.project.touch()
        projects = '<Project Path="Entry.csproj" /><Project Path="selected core/Library.csproj" />'

        def build():
            dotnet_tools.build_managed(
                "dotnet",
                solution,
                no_restore=True,
                style_projects=(self.project,),
                batch_style=True,
                **self.managed_options,
            )

        for entries, formatted in (
            (projects, [solution]),
            (projects + '<Project Path="Other.csproj" />', [self.project, self.library]),
            (projects + '<Folder Name="/App/" />', [self.project, self.library]),
        ):
            with self.subTest(entries=entries):
                self.calls.clear()
                solution.write_text(f"<Solution>{entries}</Solution>", encoding="utf-8")
                build()
                self.assertEqual(
                    [argv[2] for argv, _ in self.calls if argv[1] == "msbuild"],
                    [str(self.project), str(self.library)],
                )
                self.assertEqual(
                    [argv[3] for argv, _ in self.calls if argv[1] == "format"],
                    list(map(str, formatted)),
                )
                self.assertEqual(self.calls[-1][0][1], "build")

        self.calls.clear()
        solution.write_text(f"<Solution>{projects}</Solution>", encoding="utf-8")
        self.workspace_warning = True
        with self.assertRaisesRegex(ValueError, "workspace did not load cleanly"):
            build()
        self.assertEqual([argv[1] for argv, _ in self.calls], ["msbuild", "msbuild", "format"])

    def test_restored_fixture_checks_style_and_resolves_assembly_in_one_build(self):
        self.output_properties = {
            "TargetPath": str(self.root / "custom output" / "Fixture.Assembly.dll"),
            "TargetFrameworks": "",
        }
        properties = dotnet_tools.build_managed(
            "dotnet",
            self.project,
            no_restore=True,
            properties={"NativeRid": "win-x64"},
            verify_style=True,
            output_properties=("TargetPath", "TargetFrameworks"),
            **self.managed_options,
        )
        self.assertEqual(properties, self.output_properties)
        self.assertEqual(
            [argv[1] for argv, _ in self.calls], ["msbuild", "format", "msbuild", "format", "build"]
        )
        self.assertIn("--no-restore", self.calls[-1][0])
        self.assertIn("-p:NativeRid=win-x64", self.calls[-1][0])
        self.assertIn("-target:Build", self.calls[-1][0])
        self.assertIn("-getProperty:TargetPath,TargetFrameworks", self.calls[-1][0])

    def test_managed_build_returns_items_from_its_output_targets(self):
        self.output_properties = {"PackageId": "Fixture.Package"}
        result = dotnet_tools.build_managed(
            "dotnet",
            self.project,
            no_restore=True,
            output_targets=("OutputGroup",),
            output_properties=("PackageId",),
            output_items=("Output",),
            **self.managed_options,
        )
        self.assertEqual(result["Properties"], self.output_properties)
        self.assertEqual(result["Items"], {"Output": [{"Identity": "Fixture.dll"}]})
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(
            self.calls[0][0][1:],
            [
                "build",
                str(self.project),
                "--configuration",
                "Release",
                "--no-restore",
                "-target:Build;OutputGroup",
                "-getProperty:PackageId",
                "-getItem:Output",
            ],
        )

    def test_overridden_property_fails_before_format_or_runtime(self):
        self.override = {"Configuration": "Debug"}
        with self.assertRaisesRegex(ValueError, "cannot retain Configuration=Release"):
            self.run_restored_project()
        self.assertEqual([argv[1] for argv, _ in self.calls], ["msbuild"])

    def test_incomplete_workspace_cannot_pass_on_format_zero_exit(self):
        self.workspace_warning = True
        with self.assertRaisesRegex(ValueError, "workspace did not load cleanly"):
            self.run_restored_project()
        self.assertEqual([argv[1] for argv, _ in self.calls], ["msbuild", "format"])

    def test_reference_property_overrides_require_explicit_support(self):
        self.reference_metadata = {"AdditionalProperties": "Configuration=Other"}
        with self.assertRaisesRegex(ValueError, "cannot retain reference AdditionalProperties"):
            self.run_restored_project()
        self.assertEqual([argv[1] for argv, _ in self.calls], ["msbuild"])

    def test_native_consumer_enables_verification_before_staging_or_execution(self):
        failure = subprocess.CalledProcessError(2, ["dotnet", "format"])
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(
                binding_checks, "select_dotnet_host", return_value=("dotnet", None, False)
            ),
            patch.object(dotnet_tools, "build_managed", side_effect=failure) as build,
            patch.object(artifacts, "stage_native") as stage,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            self.check_binding("--package-source", str(self.root / "feed"))
        self.assertTrue(build.call_args.kwargs["verify_style"])
        self.assertEqual(build.call_args.kwargs["sources"], [str(self.root / "feed")])
        stage.assert_not_called()

    def test_windows_package_consumer_requires_target_native_dotnet_before_restore(self):
        source = "static class Program { static void Main() { Console.WriteLine(42); } }\n"
        package, fixture = self.consumer_package(source)
        env = {"DOTNET_BIN": "selected-dotnet", "DOTNET_CLI_UI_LANGUAGE": "en"}
        arguments = dict(
            package_id="Fixture", fixture=fixture, work_parent=self.root, argv=[str(package)]
        )
        for machine, architecture, version, accepted in (
            ("arm64", "x64", "10.0.403", False),
            ("arm64", "arm64", "9.0.100", False),
            ("arm64", "arm64", "10.0.403", True),
            ("x64", "x64", "10.0.403", True),
        ):
            with (
                self.subTest(machine=machine, architecture=architecture, version=version),
                self.windows_sdk(machine, architecture, version) as probe,
                patch.object(nuget_consumer, "subprocess_environment", return_value=env),
                patch.object(nuget, "run_isolated_consumer") as run,
            ):
                if accepted:
                    nuget_consumer.check_nuget(**arguments)
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args, ("selected-dotnet",))
                    self.assertEqual(run.call_args.kwargs["packages"], [package])
                    self.assertEqual(run.call_args.kwargs["source"], source)
                else:
                    with self.assertRaisesRegex(ValueError, "target-native .NET 10 SDK"):
                        nuget_consumer.check_nuget(**arguments)
                    run.assert_not_called()
                self.assertEqual(
                    [call.args[0] for call in probe.call_args_list],
                    [["selected-dotnet", "--info"], ["selected-dotnet", "--version"]],
                )

        with (
            patch.object(sys, "platform", "win32"),
            patch.object(
                windows,
                "host_architecture",
                side_effect=ValueError("Target-native Windows Python is required"),
            ),
            patch.object(subprocess, "check_output") as probe,
            patch.object(nuget, "run_isolated_consumer") as run,
            self.assertRaisesRegex(ValueError, "Target-native Windows Python"),
        ):
            nuget_consumer.check_nuget(**arguments)
        probe.assert_not_called()
        run.assert_not_called()

    def test_windows_consumer_preserves_existing_build_dll_on_fixture_failure(self):
        output = self.root / "custom build output"
        output.mkdir(parents=True)
        assembly = output / "Fixture.Assembly.dll"
        assembly.write_bytes(b"managed fixture")
        existing = output / "native.dll"
        existing.write_bytes(b"existing build dependency")
        accepted = self.root / "windows/win-arm64/native.dll"
        accepted.parent.mkdir(parents=True)
        accepted.write_bytes(b"accepted native dependency")
        runtime = None

        def build_fixture(*_, properties, **__):
            staged = Path(properties["BaseOutputPath"]) / "Release/net10.0" / assembly.name
            staged.parent.mkdir(parents=True)
            staged.write_bytes(assembly.read_bytes())
            return {"TargetPath": str(staged), "TargetFrameworks": ""}

        def run(argv, **options):
            nonlocal runtime
            launched = Path(argv[1])
            runtime = launched.parent
            self.assertEqual(launched.read_bytes(), b"managed fixture")
            self.assertEqual((runtime / "native.dll").read_bytes(), accepted.read_bytes())
            raise subprocess.CalledProcessError(2, argv)

        with (
            self.windows_sdk("arm64", "arm64"),
            patch.object(
                binding_checks, "subprocess_environment", return_value={"DOTNET_BIN": "dotnet"}
            ),
            patch.object(
                dotnet_tools,
                "build_managed",
                side_effect=build_fixture,
            ),
            patch.object(subprocess, "run", side_effect=run),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            self.check_binding()

        self.assertEqual(existing.read_bytes(), b"existing build dependency")
        self.assertFalse(runtime.exists())

    def test_windows_managed_consumer_rejects_emulated_dotnet_before_build(self):
        work = self.root / "work"
        with (
            self.windows_sdk("arm64", "x64") as probe,
            patch.object(
                binding_checks, "subprocess_environment", return_value={"DOTNET_BIN": "dotnet-x64"}
            ),
            patch.object(
                dotnet_tools, "build_managed", side_effect=AssertionError("Managed build started")
            ) as build,
            patch.object(artifacts, "stage_native") as stage,
            patch.object(subprocess, "run") as run,
            self.assertRaisesRegex(ValueError, "target-native .NET 10 SDK"),
        ):
            self.check_binding()
        self.assertEqual(
            [call.args[0] for call in probe.call_args_list],
            [["dotnet-x64", "--info"], ["dotnet-x64", "--version"]],
        )
        self.assertFalse(work.exists())
        build.assert_not_called()
        stage.assert_not_called()
        run.assert_not_called()

    def test_explicit_windows_x64_managed_consumer_uses_x64_sdk_and_checked_dll(self):
        dotnet = self.root / "tools/dotnet-x64/dotnet.exe"
        write_pe(dotnet, 0x8664)
        library = self.root / "windows/win-x64/native.dll"
        write_pe(library, 0x8664)
        accepted = library.read_bytes()
        output = self.root / "custom build output" / "win-x64"
        output.mkdir(parents=True)
        assembly = output / "Fixture.Assembly.dll"
        assembly.write_bytes(b"managed x64 fixture")
        (output / library.name).write_bytes(b"developer build dependency")
        environment = {
            "DOTNET_BIN": str(dotnet),
            "DOTNET_ROOT": str(self.root / "tools/dotnet"),
            "DOTNET_HOST_PATH": str(self.root / "tools/dotnet/dotnet.exe"),
        }
        launched = None

        def run(argv, **options):
            nonlocal launched
            self.assertEqual(argv[0], str(dotnet))
            launched = Path(argv[1])
            self.assertEqual(launched.read_bytes(), b"managed x64 fixture")
            self.assertEqual((launched.parent / library.name).read_bytes(), accepted)
            self.assertEqual(options["env"]["DOTNET_ROOT"], str(dotnet.parent))
            self.assertEqual(options["env"]["DOTNET_ROOT_X64"], str(dotnet.parent))
            self.assertNotIn("DOTNET_HOST_PATH", options["env"])

        def build_fixture(*_, properties, **__):
            write_pe(library, 0xAA64)
            staged = Path(properties["BaseOutputPath"]) / "Release/net10.0/win-x64" / assembly.name
            staged.parent.mkdir(parents=True)
            staged.write_bytes(assembly.read_bytes())
            return {"TargetPath": str(staged), "TargetFrameworks": ""}

        with (
            self.windows_sdk("arm64", "x64", probes=2),
            patch.object(binding_checks, "subprocess_environment", side_effect=environment.copy),
            patch.object(
                dotnet_tools,
                "build_managed",
                side_effect=build_fixture,
            ) as build,
            patch.object(subprocess, "run", side_effect=run) as execute,
            patch("builtins.print") as report,
        ):
            self.check_binding("--windows-architecture", "x64")
            build.assert_called_once()
            properties = dict(build.call_args.kwargs["properties"])
            output_path = Path(properties.pop("BaseOutputPath"))
            self.assertTrue(output_path.is_relative_to(self.root / "work"))
            self.assertEqual(
                properties,
                {
                    "UseSharedCompilation": "false",
                    "RuntimeIdentifier": "win-x64",
                    "UseAppHost": "false",
                },
            )
            execute.assert_called_once()
            report.assert_called_once_with(
                "Windows x64 managed fixture passed under emulation on ARM64."
            )
            build.reset_mock()
            execute.reset_mock()
            with self.assertRaisesRegex(ValueError, "Expected target-native x64 PE image"):
                self.check_binding("--windows-architecture", "x64")
            build.assert_not_called()
            execute.assert_not_called()
        self.assertFalse(launched.exists())
        self.assertEqual((output / library.name).read_bytes(), b"developer build dependency")

    def test_explicit_windows_x64_package_consumer_pins_rid_and_rejects_wrong_dotnet_pe(self):
        package, fixture = self.consumer_package("Console.WriteLine(42);\n")
        dotnet = self.root / "tools/dotnet-x64/dotnet.exe"
        write_pe(dotnet, 0x8664)
        arguments = dict(
            package_id="Fixture",
            fixture=fixture,
            work_parent=self.root,
            argv=[str(package), "--windows-architecture", "x64"],
        )
        with (
            self.windows_sdk("arm64", "x64") as probe,
            patch.object(
                nuget_consumer,
                "subprocess_environment",
                side_effect=lambda: {"DOTNET_BIN": str(dotnet)},
            ),
            patch.object(nuget, "run_isolated_consumer") as run,
            patch("builtins.print") as report,
        ):
            nuget_consumer.check_nuget(**arguments)
            self.assertEqual(run.call_args.args, (str(dotnet),))
            self.assertEqual(run.call_args.kwargs["runtime"], "win-x64")
            self.assertEqual(run.call_args.kwargs["packages"], [package])
            self.assertTrue(run.call_args.kwargs["require_all_packages"])
            report.assert_called_once_with(
                "Windows x64 NuGet fixture passed under emulation on ARM64."
            )
            run.reset_mock()
            probe.reset_mock()
            write_pe(dotnet, 0xAA64)
            with self.assertRaisesRegex(ValueError, "Expected target-native x64 PE image"):
                nuget_consumer.check_nuget(**arguments)
            probe.assert_not_called()
            run.assert_not_called()

    def test_explicit_windows_target_cannot_use_macos_or_reverse_emulation(self):
        for platform, architecture in (("darwin", None), ("win32", "x64")):
            with (
                self.subTest(platform=platform),
                patch.object(sys, "platform", platform),
                patch.object(windows, "host_architecture", return_value=architecture),
                patch.object(windows, "native_dotnet") as dotnet,
                patch.object(dotnet_tools, "build_managed") as build,
                self.assertRaises(ValueError),
            ):
                self.check_binding("--windows-architecture", "arm64")
            dotnet.assert_not_called()
            build.assert_not_called()
            self.assertFalse((self.root / "work").exists())
