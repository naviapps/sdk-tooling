"""NuGet archives and isolated consumers with injected external commands."""

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
import warnings
import xml.etree.ElementTree as ET
import zipfile
from contextlib import chdir
from pathlib import Path
from unittest import mock

from sdk_tooling import check_options, nuget, workspaces
from sdk_tooling import dotnet as dotnet_tools
from tests.command_fixtures import CommandTestCase


class NuGetTests(CommandTestCase):
    def run_command(self, argv, **options):
        completed = super().run_command(argv, **options)
        if argv[1:3] == ["restore", str(Path(options["cwd"]) / "Consumer.csproj")]:
            self.restore_consumer(Path(options["cwd"]), options["env"])
        return completed

    def run_consumer(self, *packages, **overrides):
        options = {
            "references": {"Example": "1.0.0"},
            "source": "// fixture",
            "work_parent": self.root / "output",
            "env": self.env,
            "runner": self.run_command,
        }
        return nuget.run_isolated_consumer(
            "dotnet", packages=list(packages), **(options | overrides)
        )

    def restore_consumer(self, work, env):
        feed, cache = work / "feed", Path(env["NUGET_PACKAGES"])
        libraries = {}
        for package in sorted(feed.glob("*.nupkg")):
            name, *version_parts = package.stem.rsplit(".", 3)
            version = ".".join(version_parts)
            relative = f"{name.lower()}/{version}"
            installed = cache / relative
            installed.mkdir(parents=True)
            (installed / f"{name.lower()}.{version}.nupkg").write_bytes(package.read_bytes())
            libraries[f"{name}/{version}"] = {"type": "package", "path": relative}
        assets = {
            "project": {"restore": {"sources": {str(feed): {}}, "packagesPath": str(cache)}},
            "packageFolders": {str(cache): {}},
            "libraries": libraries,
        }
        path = work / "obj/project.assets.json"
        path.parent.mkdir()
        path.write_text(json.dumps(assets), encoding="utf-8")

    def package(self, members=None, name="Example.1.0.0.nupkg"):
        package = self.root / name
        package.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(package, "w") as archive:
            for member, content in (
                members or {"Example.nuspec": b"<package><metadata /></package>"}
            ).items():
                archive.writestr(member, content)
        return package

    @unittest.skipIf(os.name == "nt", "Windows uses architecture-checked .NET selection")
    def test_portable_dotnet_selection_keeps_the_calling_directory_and_shim_name(self):
        target = self.file("runtime tools/multicall")
        target.chmod(0o700)
        relative = Path("runtime tools/dotnet")
        (self.root / relative).symlink_to(target)
        with chdir(self.root):
            for overrides in ({}, {"DOTNET_BIN": "dotnet"}, {"DOTNET_BIN": str(relative)}):
                with self.subTest(overrides=overrides):
                    selected = check_options.select_dotnet_host(
                        {"PATH": str(relative.parent), **overrides}, None
                    )
                    self.assertEqual(selected, (str(Path.cwd() / relative), None, False))

    def test_package_audit_checks_selected_bytes_and_retained_notices(self):
        native = self.file("accepted.dll", b"native")
        notice = self.file("LicenseKit/LICENSE", b"upstream text")
        member = "runtimes/win-arm64/native/accepted.dll"
        package = self.package(
            {
                "Example.nuspec": b'<package xmlns="urn:nuget"><metadata><id>Example</id></metadata></package>',
                member: native.read_bytes(),
                "licenses/LicenseKit/LICENSE": notice.read_bytes(),
            }
        )
        result = nuget.audit_package(
            package,
            runtime_files={member: native},
            expected_files={"licenses/LicenseKit/LICENSE": notice},
        )
        self.assertEqual(result, hashlib.sha256(package.read_bytes()).hexdigest())

    def test_package_audit_rejects_wrong_native_bytes_or_selected_runtime_set(self):
        native = self.file("accepted.dll", b"native")
        member = "runtimes/win-arm64/native/accepted.dll"
        for selection in (
            {"runtime_files": {member: native}},
            {
                "expected_runtime_members": {member},
                "expected_sha256": {member: hashlib.sha256(b"native").hexdigest()},
            },
        ):
            for members in (
                {member: b"different"},
                {member: b"native", "runtimes/win-x64/native/accepted.dll": b"native"},
                {"runtimes/win-x64/native/accepted.dll": b"native"},
            ):
                with self.subTest(selection=list(selection), members=list(members)):
                    with self.assertRaises(ValueError):
                        nuget.audit_package(self.package(members), **selection)

    def test_package_audit_requires_both_selected_sources_for_a_runtime_member(self):
        native = self.file("accepted.dll", b"native")
        different = self.file("different.dll", b"other bytes")
        member = "runtimes/win-arm64/native/accepted.dll"
        package = self.package({member: native.read_bytes()})
        for expected, runtime in ((native, different), (different, native)):
            with (
                self.subTest(expected=expected.name),
                self.assertRaisesRegex(ValueError, "Packaged bytes differ from the accepted input"),
            ):
                nuget.audit_package(
                    package, expected_files={member: expected}, runtime_files={member: runtime}
                )

    def test_package_audit_rejects_missing_or_changed_required_notice(self):
        notice = self.file("retained/LICENSE", b"correct")
        for members in ({"LICENSE": b"correct"}, {"licenses/LICENSE": b"wrong"}):
            with self.subTest(members=list(members)), self.assertRaises(ValueError):
                nuget.audit_package(
                    self.package(members), expected_files={"licenses/LICENSE": notice}
                )

    def test_package_audit_rejects_sources_debug_and_ownership_metadata(self):
        for name in (
            "lib/Example.PDB",
            "build/code.cs",
            "src/code.rs",
            "tools/run.py",
            "licenses/registry-notices.json",
            "licenses/registry-upstream-notices.json",
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                nuget.audit_package(self.package({name: b"not distributable"}))

    def test_private_content_failure_does_not_echo_suspect_bytes(self):
        samples = (
            b"/Users/Someone/private-work",
            b"C:\\Users\\Someone\\private-work",
            b".codex/private",
            b"-----BEGIN PRIVATE KEY secret",
        )
        for data in samples:
            with self.subTest(data=data):
                with self.assertRaises(ValueError) as error:
                    nuget.audit_package(self.package({"lib/Example.dll": data}))
                self.assertNotIn(data.decode(), str(error.exception))
                self.assertIn("lib/Example.dll", str(error.exception))

    def test_package_audit_keeps_policy_and_exact_input_comparison_across_chunks(self):
        name = "runtimes/osx-arm64/native/example.dylib"
        clean = b"normal bytes C:\\Users\\" + b"x" * 4096 + b"\0outside"
        native = self.file("input", clean)
        same = self.file("second-input", clean)
        selections = {"runtime_files": {name: native}, "expected_files": {name: same}}
        with mock.patch.object(nuget, "_PACKAGE_CHUNK_BYTES", 17):
            package = self.package({name: clean})
            self.assertEqual(
                nuget.audit_package(package, **selections),
                hashlib.sha256(package.read_bytes()).hexdigest(),
            )
            for different in (clean[:-1], clean + b"!", clean[:-1] + b"!"):
                same.write_bytes(different)
                with self.assertRaisesRegex(ValueError, "Packaged bytes differ"):
                    nuget.audit_package(package, **selections)
            for private in (
                b"/UsErS/path",
                b".CoDeX\\session",
                b"-----BeGiN OpEnSsH PrIvAtE KeY",
                b"D:\\uSeRs\\" + b"x" * 4096 + b"\\secret",
                b"D:\\uSeRs\\\0invalid E:\\Users\\y\\secret",
            ):
                # The split prefix, arbitrarily long username, and private
                # result after a selected source mismatch must all be seen.
                with self.assertRaisesRegex(ValueError, "Private path/material"):
                    nuget.audit_package(self.package({name: b"-" * 16 + private}), **selections)

    def test_package_audit_does_not_skip_crc_after_a_private_marker(self):
        name = "lib/Example.dll"
        data = b"/Users/private/" + b"-" * (32 * 1024)
        package = self.package({name: data})
        archive = package.read_bytes()
        tail = archive.index(data) + len(data) - 1
        package.write_bytes(archive[:tail] + b"!" + archive[tail + 1 :])
        with (
            mock.patch.object(nuget, "_PACKAGE_CHUNK_BYTES", 17),
            self.assertRaisesRegex(zipfile.BadZipFile, "Bad CRC"),
        ):
            nuget.audit_package(package)

    def test_package_audit_handles_custom_and_empty_marker_sets(self):
        member = "lib/Example.dll"
        package = self.package({member: b"-" * 8 + b"test-custom-marker"})
        with mock.patch.object(nuget, "_PACKAGE_CHUNK_BYTES", 9):
            nuget.audit_package(package, forbidden_markers=())
            with self.assertRaisesRegex(ValueError, "Private path/material"):
                nuget.audit_package(package, forbidden_markers=(b"TEST-CUSTOM-MARKER",))
            with self.assertRaisesRegex(ValueError, "Private path/material"):
                nuget.audit_package(self.package({member: b""}), forbidden_markers=(b"",))

    def test_nuspec_policy_is_explicit_and_namespace_aware(self):
        name = "Example.nuspec"
        xml = (
            b'<package xmlns="urn:nuget"><metadata>'
            b"<projectUrl>https://example.invalid</projectUrl>"
            b'<repository type="git" url="https://example.invalid/source.git"/>'
            b"</metadata></package>"
        )
        package = self.package({name: xml})
        spec = self.file("source.nuspec", xml)
        inputs = {name: spec}
        nuget.audit_package(
            package, expected_files=inputs, expected_sha256={name: hashlib.sha256(xml).hexdigest()}
        )
        for tag in ("projectUrl", "repository"):
            with (
                self.subTest(tag=tag),
                self.assertRaisesRegex(ValueError, "Forbidden package metadata"),
            ):
                nuget.audit_package(package, forbidden_nuspec_elements=(tag,))
        spec.write_bytes(xml + b" ")
        with self.assertRaisesRegex(ValueError, "Packaged bytes differ"):
            nuget.audit_package(package, expected_files=inputs)
        for url in (
            b"https://user:fixture-password@example.invalid",
            b"https://example.invalid/?token=fixture",
            b"https://example.invalid/#token",
            b"file:///local/source",
        ):
            with self.subTest(url=url):
                other = self.package({name: xml.replace(b"https://example.invalid", url, 1)})
                with self.assertRaisesRegex(ValueError, "Invalid package metadata URL"):
                    nuget.audit_package(other)

    def test_package_audit_rejects_nonportable_member_paths(self):
        for name in (
            "../native.dll",
            "/native.dll",
            "lib/./sdk.dll",
            "lib//sdk.dll",
            "C:/sdk.dll",
            "lib/sdk.dll.",
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Invalid package"):
                nuget.audit_package(self.package({name: b"native"}))

    def test_package_audit_rejects_duplicate_and_case_aliased_members(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            for name in ("lib/SDK.dll", "lib/sdk.dll"):
                with self.subTest(name=name):
                    package = self.package({"lib/SDK.dll": b"first"})
                    with zipfile.ZipFile(package, "a") as archive:
                        archive.writestr(name, b"second")
                    with self.assertRaisesRegex(ValueError, "aliased package member"):
                        nuget.audit_package(package)

    def test_raw_zip_backslashes_rejected_after_windows_name_normalization(self):
        # Write the backslash into both ZIP headers after the writer's path normalization.
        package = self.package({"runtime/native.dll": b"native"})
        data = package.read_bytes()
        self.assertEqual(data.count(b"runtime/native.dll"), 2)
        package.write_bytes(data.replace(b"runtime/native.dll", b"runtime\\native.dll"))
        with mock.patch.object(zipfile.os, "sep", "\\"):
            with zipfile.ZipFile(package) as archive:
                entry = archive.infolist()[0]
                self.assertEqual(entry.orig_filename, "runtime\\native.dll")
                self.assertEqual(entry.filename, "runtime/native.dll")
            with self.assertRaisesRegex(ValueError, "Invalid package"):
                nuget.audit_package(package)

    def test_isolated_consumer_uses_exact_local_feed_source_and_clean_environment(self):
        core = self.package(name="Core.1.0.0.nupkg")
        vendor = self.package(name="Vendor.2.0.0.nupkg")
        parent = self.root / "owned output"
        excluded = self.root / "source/target"
        tools = self.root / "tools"
        lookalike = self.root / "source/target-other"
        env = dict(
            self.env,
            PATH=os.pathsep.join(
                str(p) for p in (excluded, excluded / "release", tools, lookalike)
            ),
            DYLD_LIBRARY_PATH="source dylibs",
            LD_LIBRARY_PATH="source libraries",
            DYLD_FALLBACK_LIBRARY_PATH="fallback",
            Dotnet_Startup_Hooks="uninstalled-instrumentation.dll",
            DOTNET_ADDITIONAL_DEPS="additional dependencies",
            DOTNET_RUNTIME_ID="wrong runtime identifier",
            DOTNET_SERVICING="external servicing index",
            DOTNET_SHARED_STORE="external runtime store",
            Nuget_Packages="global cache",
            RestoreAdditionalProjectSources="unexpected feed",
            restorefallbackfolders="unexpected fallback",
            SDK_NATIVE_LIBRARY="source override",
            OtherOverride="host-owned",
        )
        before = env.copy()
        source = 'using Example;\nConsole.WriteLine("λ & owned fixture");\n'
        seen = []

        def inspect(argv, **options):
            self.run_command(argv, **options)
            work = Path(options["cwd"])
            seen.append(work)
            self.assertEqual((work / "Program.cs").read_text(), source)
            for name in (
                "Directory.Build.props",
                "Directory.Build.targets",
                "Directory.Packages.props",
            ):
                settings = ET.parse(work / name).getroot()
                self.assertEqual((settings.tag, list(settings)), ("Project", []))
            self.assertEqual((work / "Directory.Build.rsp").read_bytes(), b"")
            project = ET.parse(work / "Consumer.csproj")
            self.assertEqual(project.findtext(".//RuntimeIdentifier"), "win-arm64")
            self.assertEqual(
                [
                    (p.get("Include"), p.get("Version"))
                    for p in project.findall(".//PackageReference")
                ],
                [("Vendor", "2.0.0")],
            )
            config = ET.parse(work / "NuGet.Config")
            self.assertIsNotNone(config.find("./packageSources/clear"))
            self.assertIsNotNone(config.find("./fallbackPackageFolders/clear"))
            feeds = config.findall("./packageSources/add")
            self.assertEqual(len(feeds), 1)
            feed = Path(feeds[0].get("value"))
            self.assertEqual(feed.parent, work)
            self.assertEqual({p.name for p in feed.iterdir()}, {core.name, vendor.name})
            for package in (core, vendor):
                self.assertEqual((feed / package.name).read_bytes(), package.read_bytes())
            clean = options["env"]
            self.assertEqual(clean["NUGET_PACKAGES"], str(work / "packages"))
            for key in (
                "SDK_NATIVE_LIBRARY",
                "DYLD_LIBRARY_PATH",
                "LD_LIBRARY_PATH",
                "DYLD_FALLBACK_LIBRARY_PATH",
                "Dotnet_Startup_Hooks",
                "DOTNET_ADDITIONAL_DEPS",
                "DOTNET_RUNTIME_ID",
                "DOTNET_SERVICING",
                "DOTNET_SHARED_STORE",
                "Nuget_Packages",
                "RestoreAdditionalProjectSources",
                "restorefallbackfolders",
            ):
                self.assertNotIn(key, clean)
            self.assertEqual(clean["OtherOverride"], "host-owned")
            self.assertEqual(clean["PATH"].split(os.pathsep), [str(tools), str(lookalike)])
            return subprocess.CompletedProcess(argv, 0)

        nuget.run_isolated_consumer(
            "dotnet",
            packages=[core, vendor],
            references={"Vendor": "2.0.0"},
            source=source,
            work_parent=parent,
            env=env,
            runtime="win-arm64",
            clear_environment=("SDK_NATIVE_LIBRARY",),
            exclude_paths=(excluded,),
            runner=inspect,
        )
        self.assertEqual([call[0][1] for call in self.calls], ["restore", "run"])
        self.assertIn("--no-restore", self.calls[-1][0])
        self.assertEqual(env, before)
        self.assertTrue(all(not work.exists() for work in seen))

    def test_portable_consumer_and_build_only_do_not_execute_sdk_code(self):
        package = self.package()
        for execute in (True, False):
            self.calls.clear()

            def inspect(argv, **options):
                project = ET.parse(Path(options["cwd"]) / "Consumer.csproj")
                self.assertIsNone(project.find(".//RuntimeIdentifier"))
                self.assertEqual(project.findtext(".//SelfContained"), "false")
                return self.run_command(argv, **options)

            self.run_consumer(package, source="// SDK fixture", execute=execute, runner=inspect)
            self.assertEqual(
                [call[0][1] for call in self.calls], ["restore", "run" if execute else "build"]
            )

    def test_each_consumer_has_fresh_workspace_and_cache(self):
        package = self.package()
        workspaces = []

        def inspect(argv, **options):
            if argv[1] == "restore":
                workspaces.append(Path(options["cwd"]))
                self.assertFalse(Path(options["env"]["NUGET_PACKAGES"]).exists())
            return self.run_command(argv, **options)

        for _ in range(2):
            self.run_consumer(package, source="// SDK fixture", runner=inspect)
        self.assertEqual(len(set(workspaces)), 2)
        self.assertTrue(all(not path.exists() for path in workspaces))

    def test_isolated_consumer_preserves_the_selected_sdk_across_a_separate_staging_root(self):
        package = self.package()
        sdk_root = self.file(
            "producer/global.json",
            b'{"sdk":{"version":"10.0.403","paths":["relative install"]}}',
        ).parent.resolve()
        work_parent = self.file(
            "other/global.json", b'{"sdk":{"version":"10.0.404","rollForward":"disable"}}'
        ).parent.resolve()
        install = sdk_root / "relative install"
        expected = {"version": "10.0.403", "rollForward": "disable", "paths": [str(install)]}
        probes = []

        def inspect(argv, **options):
            if argv[1] == "msbuild":
                self.assertEqual(options["cwd"], sdk_root)
                self.assertIn("-noAutoResponse", argv)
                self.assertIn("-getProperty:MSBuildToolsPath", argv)
                probes.append(Path(argv[2]))
                return subprocess.CompletedProcess(
                    argv, 0, stdout=str(install / "sdk/10.0.403") + "\n"
                )
            pin = Path(options["cwd"]) / "global.json"
            self.assertEqual(json.loads(pin.read_bytes()), {"sdk": expected})
            return self.run_command(argv, **options)

        self.run_consumer(
            package,
            source="// SDK fixture",
            work_parent=work_parent / "build",
            sdk_root=sdk_root,
            runner=inspect,
        )
        self.assertEqual([call[0][1] for call in self.calls], ["restore", "run"])
        self.assertEqual(len(probes), 1)
        self.assertFalse(probes[0].exists())

    def test_consumer_restore_failure_propagates_and_cleans_owned_workspace(self):
        package = self.package()
        parent = self.root / "output"

        def failed(argv, **options):
            self.run_command(argv, **options)
            raise subprocess.CalledProcessError(41, argv)

        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.run_consumer(package, runner=failed)
        self.assertEqual(error.exception.returncode, 41)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(list(parent.iterdir()))

    def test_consumer_retries_windows_dll_cleanup_without_rerunning_commands(self):
        package = self.package()
        parent = self.root / "output"
        locked = PermissionError("The native library is locked")
        locked.winerror = 32
        real_cleanup = tempfile.TemporaryDirectory.cleanup
        consumer_attempts = 0

        def cleanup(directory):
            nonlocal consumer_attempts
            if Path(directory.name).name.startswith("consumer-"):
                consumer_attempts += 1
                if consumer_attempts == 1:
                    raise locked
            real_cleanup(directory)

        with (
            mock.patch.object(
                tempfile.TemporaryDirectory, "cleanup", autospec=True, side_effect=cleanup
            ),
            mock.patch.object(workspaces.time, "sleep"),
        ):
            result = self.run_consumer(package)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(consumer_attempts, 2)
        self.assertEqual([call[0][1] for call in self.calls], ["restore", "run"])
        self.assertFalse(list(parent.iterdir()))

    def test_relative_consumer_parent_yields_absolute_child_paths(self):
        package = self.package()

        def inspect(argv, **options):
            self.assertTrue(Path(options["cwd"]).is_absolute())
            project = Path(argv[2] if argv[1] == "restore" else argv[argv.index("--project") + 1])
            self.assertTrue(project.is_absolute())
            self.assertTrue(project.is_file())
            return self.run_command(argv, **options)

        with chdir(self.root):
            self.run_consumer(package, work_parent=Path("output"), runner=inspect)

    def test_duplicate_feed_names_are_rejected_before_commands(self):
        first = self.package(name="one/Example.1.0.0.nupkg")
        second = self.package(name="two/example.1.0.0.nupkg")
        with self.assertRaises(ValueError):
            self.run_consumer(first, second)
        self.assertFalse(self.calls)

    def test_restore_evidence_rejects_an_external_feed_cache_or_different_archive_before_run(self):
        package = self.package()
        for invalid, diagnostic in (
            ("sources", "outside its local feed"),
            ("cache", "outside its fresh cache"),
            ("archive", "Restored package differs"),
            ("extra archive", "Restored package differs"),
            ("missing archive", "did not retain its package archive"),
            ("path", "invalid cache path"),
        ):
            self.calls.clear()

            def restore(argv, **options):
                result = self.run_command(argv, **options)
                if argv[1] != "restore":
                    self.fail("Build or run started without valid restore evidence")
                work = Path(options["cwd"])
                assets_path = work / "obj/project.assets.json"
                assets = json.loads(assets_path.read_text(encoding="utf-8"))
                if invalid == "sources":
                    assets["project"]["restore"]["sources"][str(self.root / "other-feed")] = {}
                elif invalid == "cache":
                    assets["packageFolders"][str(self.root / "other-cache")] = {}
                elif invalid == "path":
                    assets["libraries"]["Example/1.0.0"]["path"] = "../1.0.0"
                elif invalid == "extra archive":
                    extra = work / "packages/outside/1.0.0/outside.1.0.0.nupkg"
                    extra.parent.mkdir(parents=True)
                    extra.write_bytes(b"unsafe implicit dependency")
                else:
                    installed = work / "packages/example/1.0.0/example.1.0.0.nupkg"
                    if invalid == "missing archive":
                        installed.unlink()
                    else:
                        installed.write_bytes(b"different consumed bytes")
                assets_path.write_text(json.dumps(assets), encoding="utf-8")
                return result

            with (
                self.subTest(invalid=invalid),
                self.assertRaisesRegex(ValueError, diagnostic),
            ):
                self.run_consumer(package, runner=restore)
            self.assertEqual([argv[1] for argv, _ in self.calls], ["restore"])
            self.assertFalse(list((self.root / "output").iterdir()))

    def test_required_feed_package_must_be_in_restore_graph(self):
        primary = self.package()
        companion = self.package({"Companion.nuspec": "<package/>"}, name="Companion.1.0.0.nupkg")

        def restore_without_companion(argv, **kwargs):
            result = self.run_command(argv, **kwargs)
            if argv[1] == "restore":
                path = Path(kwargs["cwd"]) / "obj/project.assets.json"
                assets = json.loads(path.read_text(encoding="utf-8"))
                del assets["libraries"]["Companion/1.0.0"]
                path.write_text(json.dumps(assets), encoding="utf-8")
            return result

        with self.assertRaisesRegex(
            ValueError, r"did not resolve required packages: Companion\.1\.0\.0\.nupkg"
        ):
            self.run_consumer(
                primary, companion, runner=restore_without_companion, require_all_packages=True
            )
        self.assertEqual([argv[1] for argv, _ in self.calls], ["restore"])
        self.assertFalse(list((self.root / "output").iterdir()))

        self.run_consumer(primary, companion, runner=restore_without_companion)
        self.run_consumer(primary, companion, require_all_packages=True)
        self.assertEqual(
            [argv[1] for argv, _ in self.calls], ["restore", "restore", "run", "restore", "run"]
        )

    def test_isolated_consumer_rejects_explicit_external_restore_properties(self):
        with self.assertRaisesRegex(ValueError, "isolated restore settings"):
            self.run_consumer(
                self.package(), properties={"RESTOREadditionalProjectSources": str(self.root)}
            )
        self.assertFalse(self.calls)

    def test_corrupt_local_feed_copy_fails_before_restore(self):
        package = self.package()
        parent = self.root / "output"

        copy = nuget.artifacts.copy_sha256

        def corrupt(source, target):
            digest = copy(source, target)
            target.seek(0)
            target.write(b"corrupt package copy")
            return digest

        with (
            mock.patch.object(nuget.artifacts, "copy_sha256", side_effect=corrupt),
            self.assertRaises(ValueError),
        ):
            self.run_consumer(package)
        self.assertFalse(self.calls)
        self.assertFalse(list(parent.iterdir()))
        with zipfile.ZipFile(package) as archive:
            self.assertIn("Example.nuspec", archive.namelist())

    def test_consumer_rejects_replaced_admitted_bytes_before_restore(self):
        manifest = (
            b"<package><metadata><id>Example</id><version>1.0.0</version></metadata></package>"
        )
        package = self.package({"Example.nuspec": manifest, "content.bin": b"accepted"}).resolve()
        admitted = {package: hashlib.sha256(package.read_bytes()).hexdigest()}
        self.package({"Example.nuspec": manifest, "content.bin": b"different"})
        with self.assertRaisesRegex(ValueError, "staging changed the accepted artifact bytes"):
            self.run_consumer(package, expected_package_hashes=admitted)
        with self.assertRaisesRegex(ValueError, "Expected hashes"):
            self.run_consumer(package, expected_package_hashes={package: None})
        self.assertFalse(self.calls)
        self.assertEqual(list((self.root / "output").iterdir()), [])

    def test_package_changed_during_consumer_is_not_reported_as_success(self):
        package = self.package()

        def changed(argv, **options):
            self.run_command(argv, **options)
            if argv[1] == "run":
                package.write_bytes(b"changed after restore")
            return subprocess.CompletedProcess(argv, 0)

        with self.assertRaises(ValueError):
            self.run_consumer(package, runner=changed)

    def test_native_aot_uses_a_separate_toolchain_restore_and_runs_the_verified_executable(self):
        member = "runtimes/win-x64/native/sdk.dll"
        package = self.package({member: b"verified native bytes"})
        toolchain_id = "Microsoft.DotNet.ILCompiler"
        arm_compiler = "runtime.win-arm64.Microsoft.DotNet.ILCompiler"
        arm_sdk = self.file("ARM SDK/dotnet.exe").resolve()
        x64_sdk = str(self.file("x64 SDK/dotnet.exe").resolve())
        environment = self.env | {
            "Dotnet_Root_Arm64": str(arm_sdk.parent),
            "DOTNET_HOST_PATH": x64_sdk,
        }

        def commands(argv, **options):
            self.run_command(argv, **options)
            work = Path(options["cwd"])
            if argv[1:] == ["--version"]:
                if argv[0] == x64_sdk:
                    self.assertTrue(work.samefile(self.root), work)
                else:
                    self.assertEqual(argv[0], str(arm_sdk))
                    self.assertEqual(options["env"]["DOTNET_HOST_PATH"], str(arm_sdk))
                    self.assertEqual(dotnet_tools.pinned_sdk_version(work), "10.0.404")
                return subprocess.CompletedProcess(argv, 0, stdout="10.0.404\n")
            if argv[1:2] in (["restore"], ["publish"]):
                expected = str(arm_sdk) if host == "arm64" else x64_sdk
                self.assertEqual(argv[0], expected)
                self.assertEqual(options["env"]["DOTNET_HOST_PATH"], expected)
            if argv[1:2] == ["restore"] and work.name == "toolchain":
                project = ET.parse(work / "Toolchain.csproj")
                self.assertEqual(project.findtext(".//PublishAot"), "true")
                self.assertEqual(project.findtext(".//RuntimeIdentifier"), "win-x64")
                self.assertEqual(project.findall(".//PackageReference"), [])
                config = ET.parse(work / "NuGet.Config")
                self.assertEqual(
                    [entry.get("value") for entry in config.findall("./packageSources/add")],
                    ["https://api.nuget.org/v3/index.json"],
                )
                names = {
                    item.get("pattern")
                    for item in config.findall("./packageSourceMapping/packageSource/package")
                }
                self.assertIn(toolchain_id, names)
                self.assertIn("Microsoft.WindowsDesktop.App.Runtime.win-x64", names)
                self.assertEqual(
                    {name for name in names if "win-arm64" in name},
                    {arm_compiler} if host == "arm64" else set(),
                )
                self.assertNotIn("Example", names)
                self.assertFalse(any("*" in name for name in names))
                cache = Path(options["env"]["NUGET_PACKAGES"])
                self.assertEqual(cache, work / "packages")
                name = (arm_compiler if host == "arm64" else toolchain_id).lower()
                archive = cache / name / "10.0.15" / f"{name}.10.0.15.nupkg"
                archive.parent.mkdir(parents=True)
                archive.write_bytes(b"compiler archive")
            elif argv[1:2] == ["restore"]:
                project = ET.parse(work / "Consumer.csproj")
                self.assertEqual(project.findtext(".//PublishAot"), "true")
                self.assertEqual(project.find(".//PackageReference").get("Include"), "Example")
                config = ET.parse(work / "NuGet.Config")
                self.assertEqual(len(config.findall("./packageSources/add")), 1)
                self.assertEqual(
                    config.find("./packageSources/add").get("value"), str(work / "feed")
                )
            elif argv[1:2] == ["publish"]:
                self.assertIn("--no-restore", argv)
                publish = Path(argv[-1])
                publish.mkdir()
                (publish / "sdk.dll").write_bytes(b"verified native bytes")
                (publish / "Consumer.exe").write_bytes(b"native executable")
            else:
                self.assertEqual(argv, [str(work / "Consumer.exe")])
                self.assertEqual(work.name, "publish")
                self.assertEqual(options["env"]["DOTNET_HOST_PATH"], x64_sdk)
            return subprocess.CompletedProcess(argv, 0)

        arguments = dict(
            packages=[package],
            references={"Example": "1.0.0"},
            source="// fixture",
            work_parent=self.root / "output",
            env=environment,
            runtime="win-x64",
            native_aot=True,
            runner=commands,
        )
        for host in ("arm64", "x64"):
            self.calls.clear()
            with (
                self.subTest(host=host),
                chdir(self.root),
                mock.patch.object(nuget.sys, "platform", "win32"),
                mock.patch.object(nuget.windows, "host_architecture", return_value=host),
                mock.patch.object(nuget.windows, "require_pe_machine") as require_machine,
            ):
                result = nuget.run_isolated_consumer(x64_sdk, **arguments)
                self.assertEqual(result.returncode, 0)
                selection = [["--version"], ["--version"]] if host == "arm64" else []
                self.assertEqual(
                    [call[0][1:2] for call in self.calls],
                    selection + [["restore"], ["restore"], ["publish"], []],
                )
                hosts = [mock.call(arm_sdk, "arm64")] if host == "arm64" else []
                require_machine.assert_has_calls(
                    hosts + [mock.call(Path(self.calls[-1][0][0]), "x64")]
                )
                self.assertEqual(require_machine.call_count, len(hosts) + 1)
                self.assertFalse(list(arguments["work_parent"].iterdir()))

        def replace_staged_dll(argv, **options):
            result = commands(argv, **options)
            if argv[1:2] == ["publish"]:
                (Path(argv[-1]) / "sdk.dll").write_bytes(b"different native bytes")
            return result

        self.calls.clear()
        with (
            mock.patch.object(nuget.sys, "platform", "win32"),
            mock.patch.object(nuget.windows, "host_architecture", return_value="x64"),
            mock.patch.object(nuget.windows, "require_pe_machine"),
            self.assertRaisesRegex(ValueError, "Published native DLLs differ"),
        ):
            nuget.run_isolated_consumer(x64_sdk, **(arguments | {"runner": replace_staged_dll}))
        self.assertEqual([call[0][1] for call in self.calls], ["restore", "restore", "publish"])

    def test_arm64_native_aot_rejects_different_sdk_version_at_standard_location(self):
        sdk = self.file("Program Files/dotnet/dotnet.exe").resolve()
        work = self.root / "consumer"
        work.mkdir()
        env = self.env | {"ProgramW6432": str(sdk.parent.parent)}
        versions = ["10.0.404", "10.0.405"]
        with (
            mock.patch.object(nuget.windows, "require_pe_machine") as machine,
            mock.patch.object(
                nuget.dotnet_tools,
                "run_command",
                side_effect=[
                    subprocess.CompletedProcess([], 0, stdout=version) for version in versions
                ],
            ) as command,
            self.assertRaisesRegex(ValueError, "Install ARM64 .NET SDK 10.0.404"),
        ):
            nuget._arm64_aot_sdk("x64-dotnet", work, env, None)
        machine.assert_called_once_with(sdk, "arm64")
        self.assertEqual(command.call_args.args[0], [sdk, "--version"])


if __name__ == "__main__":
    unittest.main()
