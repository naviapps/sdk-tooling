"""Managed formatter and NuGet integration tests using the pinned .NET SDK."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sdk_tooling import dotnet as dotnet_tools
from sdk_tooling import nuget, quality, vm_environment
from tests.git_fixtures import fixture_git


@unittest.skipUnless(
    os.environ.get("SDK_TOOLING_TEST_DOTNET") == "1", "Requires the prepared .NET SDK"
)
class DotnetIntegrationTests(unittest.TestCase):
    def test_managed_formatter_updates_only_the_selected_directories(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ))
        vm_environment.set_value(os.environ, vm_environment.Variable.SOURCE_FILES, None)
        vm_environment.set_value(os.environ, vm_environment.Variable.SOURCE_FILES_SHA256, None)
        fixture_git(root, "init", "--quiet")

        def write(relative):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(sample, encoding="utf-8", newline="")
            return path

        sample = "class Example{int Value;}\n"
        selected = [
            write(directory + "/Example.cs")
            for directory in (
                "bindings/dotnet/src",
                "fixtures/consumers/dotnet",
                "fixtures/acceptance/windows",
            )
        ]
        excluded = [
            write(name)
            for name in ("bindings/dotnet/obj/Generated.cs", "fixtures/other/Example.cs")
        ]
        quality.check(root, write=True, languages=["python"], dotnet=True)
        for source in selected:
            self.assertNotEqual(source.read_text(encoding="utf-8"), sample, source)
        for source in excluded:
            self.assertEqual(source.read_text(encoding="utf-8"), sample, source)
        quality.check(root, languages=["python"], dotnet=True)

    @staticmethod
    def select_sdk(root):
        pin = Path(__file__).resolve().parents[1] / "global.json"
        shutil.copyfile(pin, root / pin.name)

    @staticmethod
    def package(folder, name, dependency=None, targets=None):
        package = folder / f"{name}.1.0.0.nupkg"
        dependencies = (
            f'<dependencies><dependency id="{dependency}" version="[1.0.0]" /></dependencies>'
            if dependency
            else ""
        )
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr(
                f"{name}.nuspec",
                f"<package><metadata><id>{name}</id><version>1.0.0</version>"
                "<authors>Fixture</authors><description>Local fixture</description>"
                f"{dependencies}</metadata></package>",
            )
            archive.writestr("lib/net10.0/_._", "")
            if targets is not None:
                archive.writestr(f"build/{name}.targets", targets)
        return package

    def test_public_consumer_matches_package_id_case_without_selecting_another_id(self):
        cli = Path(__file__).resolve().parents[1] / "ci/run_sdk_tooling.py"
        with tempfile.TemporaryDirectory(prefix="nuget-consumer-id-") as directory:
            root = Path(directory)
            self.select_sdk(root)
            package = self.package(root, "Example.Bindings")
            source = root / "fixtures/consumers/dotnet/Program.cs"
            source.parent.mkdir(parents=True)
            source.write_text(
                'Console.WriteLine("Independent consumer executed");\n', encoding="utf-8"
            )
            for package_id, accepted in (("example.other", False), ("example.bindings", True)):
                with self.subTest(package_id=package_id):
                    (root / "sdk-tooling.toml").write_text(
                        f'[checks.nuget]\npackage_id = "{package_id}"\n'
                        f'fixtures = ["{source.relative_to(root).as_posix()}"]\n',
                        encoding="utf-8",
                    )
                    invocation = subprocess.run(
                        [sys.executable, "-I", "-B", cli, "nuget-consumer", package.name],
                        cwd=root,
                        capture_output=True,
                        text=True,
                    )
                    if accepted:
                        self.assertEqual(
                            invocation.returncode, 0, invocation.stdout + invocation.stderr
                        )
                        self.assertIn("Independent consumer executed", invocation.stdout)
                    else:
                        self.assertNotEqual(invocation.returncode, 0)
                        self.assertIn("Package identity/version does not match", invocation.stderr)
                        self.assertFalse((root / ".native-build").exists())

    def test_native_package_is_reproducible_with_changed_timestamps_and_stale_cache(self):
        with tempfile.TemporaryDirectory(prefix="native-package-timestamp-") as directory:
            root = Path(directory).resolve()
            self.select_sdk(root)
            project = root / "bridge/src/Unrelated.csproj"
            project.parent.mkdir(parents=True)
            inherited_settings = root / "bridge/Directory.Build.props"
            inherited_settings.write_text(
                '<Project><ItemGroup><AssemblyMetadata Include="Settings" Value="directory-policy" />'
                "</ItemGroup></Project>",
                encoding="utf-8",
            )
            project.write_text(
                """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <PackageId>TimestampFixture</PackageId>
    <GenerateDocumentationFile>true</GenerateDocumentationFile>
    <PackageReadmeFile>README.md</PackageReadmeFile>
    <PackageLicenseFile>LICENSE</PackageLicenseFile>
    <PublishRepositoryUrl>false</PublishRepositoryUrl>
    <EnableSourceControlManagerQueries>false</EnableSourceControlManagerQueries>
    <PathMap>$(MSBuildProjectDirectory)=/timestamp-fixture</PathMap>
  </PropertyGroup>
  <ItemGroup>
    <PackageReference Include="BuildDependency" Version="1.0.0" />
    <None Include="../../README.md;../../LICENSE" Pack="true" PackagePath="/" />
    <None Include="$(SdkNativeRuntimeAssets)/**/*" Pack="true"
          Condition="'$(SdkNativeRuntimeAssets)' != ''"
          PackagePath="runtimes/%(RecursiveDir)%(Filename)%(Extension)" />
  </ItemGroup>
</Project>
""",
                encoding="utf-8",
            )
            package_files = {name: root / name for name in ("README.md", "LICENSE")}
            for name, path in package_files.items():
                path.write_text(name, encoding="utf-8")
            config = root / "NuGet.Config"
            config.write_text(
                "<configuration><packageSources><clear /></packageSources></configuration>"
            )
            (root / "sdk-tooling.toml").write_text(
                """[distribution.nuget]
package_id = "TimestampFixture"
project = "bridge/src/Unrelated.csproj"
nuget_config = "NuGet.Config"
readme = "README.md"
license = "LICENSE"
""",
                encoding="utf-8",
            )
            native_dir = root / ".native-build/windows/win-x64"
            native_dir.mkdir(parents=True)
            library = native_dir / "fixture.dll"
            library.write_bytes(b"unchanged native fixture")
            record = {"outputs": {library.name: hashlib.sha256(library.read_bytes()).hexdigest()}}
            (native_dir / "native-build.json").write_text(json.dumps(record), encoding="utf-8")
            native = SimpleNamespace(
                root=root,
                version="1.2.3",
                library="fixture",
                build_sources=dict,
                notice_root=root / "notices",
            )
            fresh, stale = root / "fresh feed", root / "stale feed"
            for feed, marker in ((fresh, "fresh-dependency"), (stale, "stale-dependency")):
                feed.mkdir()
                self.package(
                    feed,
                    "BuildDependency",
                    targets=(
                        f'<Project><ItemGroup><AssemblyMetadata Include="Dependency" Value="{marker}" />'
                        "</ItemGroup></Project>"
                    ),
                )
            env = dotnet_tools.subprocess_environment()
            dotnet = env.get("DOTNET_BIN") or shutil.which("dotnet")
            self.assertIsNotNone(
                dotnet, "The prepared .NET SDK is required for native package tests"
            )
            stale_env = dict(env, NUGET_PACKAGES=str(root / "obj/stale-cache"))
            subprocess.run(
                [dotnet, "restore", project, "--configfile", config, "--source", stale],
                cwd=root,
                env=stale_env,
                check=True,
            )
            stale_env.update(
                NUGET_FALLBACK_PACKAGES=stale_env["NUGET_PACKAGES"],
                RestoreAdditionalProjectSources=str(stale),
                _WorkloadLibraryPacksFolder=str(stale),
            )
            config.write_text(
                "<configuration><packageSources><clear /></packageSources>"
                '<fallbackPackageFolders><clear /><add key="stale" value="obj/stale-cache" />'
                "</fallbackPackageFolders></configuration>",
                encoding="utf-8",
            )
            with mock.patch.object(nuget.windows, "_verify_receipt"):
                arguments = dict(
                    native=native,
                    runtimes=["win-x64"],
                    sources=[fresh],
                )
                package = nuget.pack_declared(
                    root,
                    environment=dict(env, NUGET_PACKAGES=str(root / "obj/reference-cache")),
                    **arguments,
                )
                first = hashlib.sha256(package.read_bytes()).hexdigest()
                for path in [library, *package_files.values()]:
                    os.utime(path, (1700000000, 1700000000))
                package = nuget.pack_declared(root, environment=stale_env, **arguments)
                empty = root / "empty feed"
                empty.mkdir()
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    nuget.pack_declared(
                        root, environment=stale_env, **(arguments | {"sources": [empty]})
                    )
                self.assertEqual(error.exception.cmd[1], "restore")
            self.assertEqual(hashlib.sha256(package.read_bytes()).hexdigest(), first)
            receipt = json.loads(package.with_suffix(".nupkg.json").read_bytes())
            self.assertEqual(
                receipt["managedInputs"]["bridge/Directory.Build.props"],
                hashlib.sha256(inherited_settings.read_bytes()).hexdigest(),
            )
            with zipfile.ZipFile(package) as archive:
                assembly = archive.read("lib/net10.0/Unrelated.dll")
                self.assertIn(b"fresh-dependency", assembly)
                self.assertIn(b"directory-policy", assembly)
                self.assertEqual(
                    {entry.date_time for entry in archive.infolist()}, {(1980, 1, 1, 0, 0, 0)}
                )

    def test_parent_build_and_runtime_settings_do_not_change_a_clean_consumer(self):
        env = dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT="1", DOTNET_NOLOGO="1")
        dotnet = env.get("DOTNET_BIN") or shutil.which("dotnet")
        self.assertIsNotNone(dotnet, "The prepared .NET SDK is required for native consumer tests")
        with tempfile.TemporaryDirectory(prefix="consumer-parent-fixture-") as directory:
            root = Path(directory)
            self.select_sdk(root)
            package = self.package(root, "IsolationFixture")
            for name, value in {
                "Directory.Build.props": '<Project><Import Project="missing-parent-props"/></Project>',
                "Directory.Build.targets": '<Project><Import Project="missing-parent-targets"/></Project>',
                "Directory.Packages.props": (
                    "<Project><PropertyGroup><ManagePackageVersionsCentrally>true"
                    "</ManagePackageVersionsCentrally></PropertyGroup></Project>"
                ),
                "Directory.Build.rsp": "/p:DefineConstants=PARENT_RESPONSE",
            }.items():
                (root / name).write_text(value, encoding="utf-8")
            nuget.run_isolated_consumer(
                dotnet,
                packages=[package],
                references={"IsolationFixture": "1.0.0"},
                source=(
                    "#if PARENT_RESPONSE\n#error Parent response leaked\n#endif\n"
                    'Console.WriteLine("Clean fixture executed");'
                ),
                work_parent=root,
                env=dict(env, DOTNET_STARTUP_HOOKS=str(root / "missing-startup-hook.dll")),
            )

    def test_installed_consumer_only_resolves_declared_transitive_package_archives(self):
        dotnet = os.environ.get("DOTNET_BIN") or shutil.which("dotnet")
        self.assertIsNotNone(dotnet, "The prepared .NET SDK is required for native consumer tests")
        with tempfile.TemporaryDirectory(prefix="consumer-restore-fixture-") as directory:
            root = Path(directory)
            self.select_sdk(root)
            outside = root / "extra feed"
            outside.mkdir()
            dependency = self.package(outside, "ConsumerDependency")
            package = self.package(root, "ConsumerPrimary", dependency="ConsumerDependency")
            env = dict(
                os.environ,
                DOTNET_CLI_TELEMETRY_OPTOUT="1",
                DOTNET_CLI_UI_LANGUAGE="en",
                DOTNET_NOLOGO="1",
                RestoreAdditionalProjectSources=str(outside),
                # Model an installed SDK with an offline workload feed.
                _WorkloadLibraryPacksFolder=str(outside),
            )
            options = {
                "references": {"ConsumerPrimary": "1.0.0"},
                "source": 'Console.WriteLine("Verified local closure executed");',
                "work_parent": root,
                "env": env,
            }

            def capture(argv, **kwargs):
                return subprocess.run(argv, **kwargs, capture_output=True, text=True)

            with self.assertRaises(subprocess.CalledProcessError) as error:
                nuget.run_isolated_consumer(dotnet, packages=[package], runner=capture, **options)
            self.assertEqual(error.exception.cmd[1], "restore")
            output = error.exception.stdout + error.exception.stderr
            self.assertIn("NU1101", output)
            self.assertIn("ConsumerDependency", output)

            for runtime in (None, "win-arm64"):
                with self.subTest(runtime=runtime):
                    result = nuget.run_isolated_consumer(
                        dotnet,
                        packages=[package, dependency],
                        require_all_packages=True,
                        runner=capture,
                        runtime=runtime,
                        execute=runtime is None,
                        **options,
                    )
                    if runtime is None:
                        self.assertIn("Verified local closure executed", result.stdout)
