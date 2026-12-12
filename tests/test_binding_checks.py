import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import Mock, patch

from sdk_tooling import binding_checks, check_options
from sdk_tooling.__main__ import main


class BindingChecksTests(unittest.TestCase):
    def test_public_binding_help_does_not_require_sdk_setup(self):
        cli = Path(__file__).resolve().parents[1] / "ci/run_sdk_tooling.py"
        with tempfile.TemporaryDirectory() as directory:
            for arguments, option in (
                (["c", "--help"], "--library"),
                (["c", "--library", "example.dll", "-h"], "--library"),
                (["dotnet", "-h"], "--native-root"),
            ):
                with self.subTest(arguments=arguments):
                    help_text = subprocess.run(
                        [sys.executable, "-I", "-B", cli, "check-binding", *arguments],
                        cwd=directory,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(help_text.returncode, 0, help_text.stderr)
                    self.assertIn(option, help_text.stdout)
                    self.assertIn("--windows-architecture", help_text.stdout)

    def test_portable_binding_does_not_add_a_windows_target_argument(self):
        args = ["--library", "libExample.dll"]
        with patch("sys.platform", "win32"):
            self.assertEqual(check_options.windows_x64_options(args, windows_x64=False), args)

    def test_windows_managed_binding_selects_a_dll_without_a_framework_declaration(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "sdk-tooling.toml").write_text(
            """[checks.bindings]
ffi = "native"
dotnet_project = "tests/ManagedBindings.csproj"
windows_x64 = true
""",
            encoding="utf-8",
        )
        native = root / "native"
        native.mkdir()
        (native / "Cargo.toml").write_text('[package]\nname = "generic-sdk"\n', encoding="utf-8")
        for options in ([], ["--native-root", "owned DLLs"]):
            with (
                self.subTest(options=options),
                chdir(root),
                patch.object(sys, "platform", "win32"),
                patch.object(binding_checks, "check_dotnet") as check,
            ):
                self.assertEqual(main(["check-binding", "dotnet", *options]), 0)
                check.assert_called_once()
                arguments = check.call_args.kwargs
                self.assertIsNone(arguments["framework"])
                self.assertEqual(arguments["library_name"], "generic_sdk")
                self.assertEqual(arguments["project"], root / "tests/ManagedBindings.csproj")
                self.assertEqual(arguments["windows_root"], root / ".native-build/windows")
                self.assertEqual(arguments["argv"], [*options, "--windows-architecture", "x64"])

    def test_managed_binding_uses_the_original_frozen_dll_after_restore(self):
        for change in (None, "snapshot", "output"):
            with (
                self.subTest(change=change),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory).resolve()
                native = root / "accepted"
                native.mkdir()
                library = native / "example.dll"
                library.write_bytes(b"accepted")
                assembly = root / "build" / "Fixture.dll"
                assembly.parent.mkdir()
                assembly.write_bytes(b"assembly")

                def build(*_args, env, properties, **_kwargs):
                    nonlocal snapshot
                    work = Path(env["NUGET_PACKAGES"]).parent
                    snapshot = work / "native" / library.name
                    self.assertEqual(snapshot.read_bytes(), b"accepted")
                    self.assertEqual(Path(properties["BaseOutputPath"]), work / "app")
                    library.write_bytes(b"producer changed during restore")
                    if change == "snapshot":
                        snapshot.write_bytes(b"changed snapshot")
                    if change == "output":
                        return {"TargetPath": str(assembly)}
                    staged = work / "app" / "Release/net10.0/win-x64" / assembly.name
                    staged.parent.mkdir(parents=True)
                    staged.write_bytes(b"disposable assembly")
                    return {"TargetPath": str(staged)}

                def run(command, **_kwargs):
                    destination = Path(command[1]).with_name(library.name)
                    self.assertEqual(destination.read_bytes(), b"accepted")
                    self.assertEqual(Path(command[1]).read_bytes(), b"disposable assembly")
                    self.assertEqual(Path(command[1]).parent.parent.name, "net10.0")
                    self.assertFalse(snapshot.exists())

                snapshot = None
                with (
                    patch.object(sys, "platform", "win32"),
                    patch.object(
                        binding_checks, "select_dotnet_host", return_value=("dotnet", "x64", False)
                    ),
                    patch.object(binding_checks.windows, "require_pe_machine"),
                    patch.object(binding_checks.dotnet_tools, "build_managed", side_effect=build),
                    patch.object(binding_checks.subprocess, "run", side_effect=run) as launch,
                ):

                    def verify():
                        binding_checks.check_dotnet(
                            project=root / "Fixture.csproj",
                            nuget_config=root / "NuGet.Config",
                            framework=None,
                            library_name="example",
                            windows_root=root,
                            work_parent=root / "check",
                            cwd=root,
                            argv=["--native-root", str(native), "--windows-architecture", "x64"],
                        )

                    if change == "snapshot":
                        with self.assertRaisesRegex(
                            ValueError, "changed the accepted artifact bytes"
                        ):
                            verify()
                        launch.assert_not_called()
                    elif change == "output":
                        with self.assertRaisesRegex(ValueError, "inside its output root"):
                            verify()
                        launch.assert_not_called()
                    else:
                        verify()
                        launch.assert_called_once()
                    self.assertEqual(assembly.read_bytes(), b"assembly")
                    self.assertFalse(assembly.with_name(library.name).exists())

    def test_framework_bundle_is_selected_from_the_installed_consumer_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "sdk-tooling.toml").write_text(
                """[checks.bindings]
abi_fixture = "ffi/tests/ownership.c"
ffi = "ffi"

[checks.rust_c.c]
framework = "Artifacts/CExample.framework"
""",
                encoding="utf-8",
            )
            actions = Mock()
            with (
                patch.object(binding_checks, "check_c", actions.check),
                patch.object(binding_checks.c_headers, "prepare_generated", actions.prepare),
            ):
                binding_checks.run_check("c", root=root, argv=[])
            actions.prepare.assert_called_once_with(root)
            actions.check.assert_called_once_with(
                source=root / "ffi/tests/ownership.c",
                include_dirs=(root / "ffi/include",),
                library=root / "Artifacts/CExample.framework/CExample",
                work_parent=root / ".native-build",
                argv=[],
            )
            self.assertEqual([call[0] for call in actions.mock_calls], ["prepare", "check"])

    @unittest.skipUnless(sys.platform == "darwin", "Requires the macOS linker")
    def test_c_binding_links_a_library_in_a_comma_separated_path(self):
        with tempfile.TemporaryDirectory(prefix="SDK, native path ") as directory:
            root = Path(directory).resolve()
            native = root / "native.c"
            library = root / "libFixture.dylib"
            source = root / "probe.c"
            native.write_text("int fixture(void) { return 17; }\n", encoding="utf-8")
            source.write_text(
                "extern int fixture(void);\nint main(void) { return fixture() == 17 ? 0 : 1; }\n",
                encoding="utf-8",
            )
            subprocess.run(
                [
                    "xcrun",
                    "clang",
                    "-dynamiclib",
                    "-install_name",
                    "@rpath/libFixture.dylib",
                    "-o",
                    library,
                    native,
                ],
                check=True,
            )
            binding_checks.check_c(
                source=source,
                include_dirs=(root,),
                library=library,
                work_parent=root / "check",
                argv=[],
            )
