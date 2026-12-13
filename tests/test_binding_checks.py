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
            for arguments in (["c", "--help"], ["c", "--library", "example.dll", "-h"]):
                with self.subTest(arguments=arguments):
                    help_text = subprocess.run(
                        [sys.executable, "-I", "-B", cli, "check-binding", *arguments],
                        cwd=directory,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(help_text.returncode, 0, help_text.stderr)
                    self.assertIn("--library", help_text.stdout)
                    self.assertIn("--windows-architecture", help_text.stdout)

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
                binding_checks.run_check(root=root, argv=[])
            actions.prepare.assert_called_once_with(root)
            actions.check.assert_called_once_with(
                source=root / "ffi/tests/ownership.c",
                include_dirs=(root / "ffi/include",),
                library=root / "Artifacts/CExample.framework/CExample",
                work_parent=root / ".native-build",
                argv=[],
                windows_x64=False,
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
