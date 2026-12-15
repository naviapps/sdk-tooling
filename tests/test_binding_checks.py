import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sdk_tooling import binding_checks


def _products(root):
    return {
        name: SimpleNamespace(
            ffi=root / "crates" / (name + "-ffi"),
            artifact=root / "Artifacts" / (module + ".xcframework"),
            module=module,
        )
        for name, module in (("reader", "CReader"), ("writer", "CWriter"))
    }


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
                    self.assertIn("--xcframework", help_text.stdout)
                    self.assertIn("--windows-layout", help_text.stdout)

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

    def test_xcframework_checks_each_product_using_the_selected_artifacts_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            products = _products(root)
            for override in (None, root / "alternate, artifacts"):
                with (
                    self.subTest(override=override),
                    patch.dict(os.environ),
                    patch.object(binding_checks.sys, "platform", "darwin"),
                    patch.object(binding_checks, "xcframeworks", return_value=products),
                    patch.object(binding_checks.subprocess, "run") as run,
                ):
                    if override is None:
                        os.environ.pop("ARTIFACTS", None)
                    else:
                        os.environ["ARTIFACTS"] = str(override)
                    binding_checks.run_check(root=root, argv=["--xcframework"])
                self.assertEqual(run.call_count, 3 * len(products))
                for index, (name, product) in enumerate(products.items()):
                    layout, link, launch = run.call_args_list[index * 3 : index * 3 + 3]
                    self.assertEqual(
                        layout.args[0],
                        [
                            "xcrun",
                            "clang",
                            "-std=c11",
                            "-Wall",
                            "-Wextra",
                            "-Werror",
                            "-I",
                            product.ffi / "include",
                            "-fsyntax-only",
                            product.ffi / "tests/c/layout.c",
                        ],
                    )
                    command = link.args[0]
                    search_path = str(
                        (override or root / "Artifacts")
                        / product.artifact.name
                        / "macos-arm64_x86_64"
                    )
                    self.assertEqual(command[command.index("-F") + 1], search_path)
                    self.assertEqual(command[command.index("-rpath") + 2], search_path)
                    self.assertIn("-fsanitize=address", command)
                    self.assertIn("-std=c11", command)
                    self.assertIn(str(product.ffi / "include"), command)
                    self.assertIn(str(product.ffi / "tests/c/ownership.c"), command)
                    self.assertEqual(command[command.index("-framework") + 1], product.module)
                    executable = Path(command[-1])
                    self.assertEqual(executable.name, name)
                    self.assertEqual(executable.parent.parent, root / ".native-build")
                    self.assertEqual(launch.args[0], [str(executable)])
                    self.assertTrue(all(call.kwargs["check"] for call in (layout, link, launch)))
                    self.assertFalse(executable.parent.exists())

    def test_windows_layout_checks_each_product_with_host_clang(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(binding_checks.sys, "platform", "linux"),
            patch.object(binding_checks.shutil, "which", return_value="/bin/clang"),
            patch.object(binding_checks.subprocess, "run") as run,
        ):
            root = Path(directory).resolve()
            (root / "sdk-tooling.toml").write_text(
                """[[native.artifacts]]
id = "reader"
ffi = "crates/reader-ffi"
symbol_prefix = "reader_"

[[native.artifacts]]
id = "writer"
symbol_prefix = "writer_"
""",
                encoding="utf-8",
            )
            binding_checks.run_check(root=root, argv=["--windows-layout"])
        ffi_paths = (root / "crates/reader-ffi", root / "crates/ffi")
        self.assertEqual(run.call_count, len(ffi_paths))
        for call, ffi in zip(run.call_args_list, ffi_paths, strict=True):
            self.assertEqual(
                call.args[0],
                [
                    "/bin/clang",
                    "--target=x86_64-pc-windows-msvc",
                    "-std=c11",
                    "-ffreestanding",
                    "-I",
                    ffi / "include",
                    "-fsyntax-only",
                    ffi / "tests/c/layout.c",
                ],
            )
            self.assertTrue(call.kwargs["check"])

    def test_windows_layout_skips_only_when_clang_is_absent(self):
        root = Path("unused")
        with (
            patch.object(binding_checks, "product_options", return_value=(root, {"reader": {}})),
            patch.object(binding_checks.shutil, "which", return_value=None) as which,
            patch.object(binding_checks.subprocess, "run") as run,
            patch("builtins.print") as print_message,
        ):
            binding_checks.run_check(root=root, argv=["--windows-layout"])
            run.assert_not_called()
            self.assertIn("Clang unavailable", print_message.call_args.args[0])
            which.return_value = "/bin/clang"
            run.side_effect = subprocess.CalledProcessError(1, ["/bin/clang"])
            with self.assertRaises(subprocess.CalledProcessError):
                binding_checks.run_check(root=root, argv=["--windows-layout"])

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
