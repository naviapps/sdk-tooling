import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from sdk_tooling import binding_checks


class BindingChecksTests(unittest.TestCase):
    def test_public_binding_help_does_not_require_sdk_setup(self):
        cli = Path(__file__).resolve().parents[1] / "ci/run_sdk_tooling.py"
        with tempfile.TemporaryDirectory() as directory:
            for arguments in (["c", "--help"], ["c", "--library", "example.dylib", "-h"]):
                with self.subTest(arguments=arguments):
                    help_text = subprocess.run(
                        [sys.executable, "-I", "-B", cli, "check-binding", *arguments],
                        cwd=directory,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(help_text.returncode, 0, help_text.stderr)
                    self.assertIn("--library", help_text.stdout)
                    self.assertNotIn("--windows-architecture", help_text.stdout)

    def test_windows_uses_the_sdk_acceptance_command_before_preparation(self):
        with (
            patch.object(binding_checks.sys, "platform", "win32"),
            patch.object(binding_checks.c_headers, "prepare_generated") as prepare,
            patch.object(binding_checks.c_compiler, "compile_c") as compile_c,
            self.assertRaisesRegex(ValueError, "On Windows, run the SDK's acceptance command"),
        ):
            binding_checks.run_check(root=Path("unused"), argv=[])
        prepare.assert_not_called()
        compile_c.assert_not_called()

    def test_framework_bundle_is_selected_from_the_installed_consumer_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "sdk-tooling.toml").write_text(
                """[checks.bindings]
abi_fixture = "ffi/tests/ownership.c"
ffi = "ffi"
macos_c_standard = "c17"
macos_address_sanitizer = true

[checks.rust_c.c]
framework = "Artifacts/CExample.framework"
""",
                encoding="utf-8",
            )
            library = root / "Artifacts/CExample.framework/CExample"
            library.parent.mkdir(parents=True)
            library.touch()
            actions = Mock()
            with (
                patch.object(binding_checks.sys, "platform", "darwin"),
                patch.object(binding_checks.c_compiler, "compile_c", actions.compile),
                patch.object(binding_checks.c_headers, "prepare_generated", actions.prepare),
                patch.object(binding_checks.subprocess, "run", actions.launch),
            ):
                binding_checks.run_check(root=root, argv=[])
            actions.prepare.assert_called_once_with(root)
            work = actions.compile.call_args.kwargs["cwd"]
            self.assertEqual(work.parent, root / ".native-build")
            environment = actions.compile.call_args.kwargs["env"]
            actions.compile.assert_called_once_with(
                root / "ffi/tests/ownership.c",
                output=work / "abi",
                include_dirs=(root / "ffi/include",),
                compiler=("xcrun", "clang"),
                standard="c17",
                libraries=(library,),
                flags=(
                    "-Xlinker",
                    "-rpath",
                    "-Xlinker",
                    str(root / "Artifacts"),
                    "-fsanitize=address",
                ),
                env=environment,
                cwd=work,
            )
            actions.launch.assert_called_once_with(
                [str(work / "abi")], cwd=work, env=environment, check=True
            )
            self.assertEqual(
                [call[0] for call in actions.mock_calls], ["prepare", "compile", "launch"]
            )

    @unittest.skipUnless(sys.platform == "darwin", "Requires the macOS linker")
    def test_c_binding_links_a_library_in_a_comma_separated_path(self):
        with tempfile.TemporaryDirectory(prefix="SDK, native path ") as directory:
            root = Path(directory).resolve()
            native = root / "native.c"
            library = root / "libFixture.dylib"
            source = root / "probe.c"
            native.write_text("int fixture(void) { return 17; }\n", encoding="utf-8")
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
            for version, sanitizer, options in (
                ("201112L", 0, ""),
                ("201710L", 1, 'macos_c_standard = "c17"\nmacos_address_sanitizer = true\n'),
            ):
                with self.subTest(version=version, sanitizer=sanitizer):
                    (root / "sdk-tooling.toml").write_text(
                        '[checks.bindings]\nabi_fixture = "probe.c"\n'
                        + options
                        + '[checks.rust_c.c]\nframework = "Artifacts/CUnused.framework"\n',
                        encoding="utf-8",
                    )
                    source.write_text(
                        f"""
#if __STDC_VERSION__ != {version} || __has_feature(address_sanitizer) != {sanitizer}
#error Unexpected C binding compile options
#endif
extern int fixture(void);
int main(void) {{ return fixture() == 17 ? 0 : 1; }}
""",
                        encoding="utf-8",
                    )
                    binding_checks.run_check(root=root, argv=["--library", str(library)])
