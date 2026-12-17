"""Check C declaration selection and how native tooling uses generated artifacts."""

import json
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock, patch

from sdk_tooling import c_headers
from sdk_tooling.__main__ import main
from sdk_tooling.artifacts import hashes
from sdk_tooling.native_plan import ffi_product
from sdk_tooling.registry_sources import RegistryArchiveIndex
from sdk_tooling.windows_delivery import _stage_c_headers
from sdk_tooling.xcframework import xcframework
from tests.filesystem_fixtures import symlink_or_skip


class CHeaderTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="C headers "))
        self.root = Path(directory).resolve()
        self.enterContext(patch.object(Path, "cwd", return_value=self.root))
        self.cbindgen = self.root / "tools" / "cbindgen"
        self.tool = self.enterContext(
            patch.object(c_headers.quality, "tool", return_value=str(self.cbindgen))
        )
        self.generator = self.enterContext(
            patch.object(
                c_headers.cargo_tools, "run", return_value=CompletedProcess([], 0, b"", b"")
            )
        )
        self.write("rust-toolchain.toml", b'[toolchain]\nchannel = "1.99.1"\n')
        self.write(
            "sdk-tooling.toml",
            b'[[native.artifacts]]\nid = "alpha"\nsymbol_prefix = "alpha_"\nminimum_macos = "26.0"\n'
            b'[[native.artifacts]]\nid = "beta"\nsymbol_prefix = "beta_"\nffi = "crates/beta"\n',
        )
        for directory, module in (("crates/ffi", "CAlpha"), ("crates/beta", "CBeta")):
            umbrella = "umbrella = false\n" if module == "CBeta" else ""
            self.write(
                f"{directory}/Cargo.toml",
                (
                    f'[package]\nname = "{module.lower()}"\n'
                    f'[package.metadata.c-bindings]\nmodule = "{module}"\ngenerated = true\n{umbrella}'
                ).encode("utf-8"),
            )
        self.write("crates/ffi/cbindgen-windows.toml", b'language = "C"\n')

    def write(self, relative, contents):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def write_windows_bindings(self):
        portable = self.write("crates/ffi/include/alpha.h", b"void alpha_run(void);\n")
        windows = self.write(
            "crates/ffi/include/windows/alpha_windows.h", b"void alpha_windows_run(void);\n"
        )
        self.write(
            "crates/ffi/module.modulemap",
            b'framework module CAlpha {\n  umbrella header "alpha.h"\n  export *\n}\n',
        )
        return portable, windows

    def generator_request(self, *, env, verify):
        self.tool.assert_called_once_with(self.root, "cbindgen", "cargo:cbindgen", env=env)
        self.generator.assert_called_once()
        command = ["stage", "--root", self.root, "--cbindgen", self.cbindgen]
        if verify:
            command.append("--verify")
        self.assertEqual(self.generator.call_args.args, (self.root, "c-declarations", command))
        options = self.generator.call_args.kwargs
        self.assertIs(options["env"], env)
        return json.loads(options["input"])

    def test_generates_or_checks_declarations_for_the_selected_product(self):
        for operation, verify in (("generate", False), ("check", True)):
            with self.subTest(operation=operation):
                self.tool.reset_mock()
                self.generator.reset_mock()
                self.assertEqual(main(["c-headers", operation, "--product", "alpha"]), 0)
                self.assertEqual(
                    self.generator_request(env=None, verify=verify),
                    [
                        {
                            "package": "calpha",
                            "ffi": "crates/ffi",
                            "module": "CAlpha",
                            "prefix": "alpha_",
                            "umbrella": True,
                        }
                    ],
                )

    def test_checks_all_declarations_with_the_requested_environment(self):
        env = {"PATH": str(self.root / "tools"), "TARGET": "x86_64-pc-windows-msvc"}

        c_headers.prepare_generated(self.root, env=env, verify=True)

        alpha, beta = self.generator_request(env=env, verify=True)
        self.assertEqual(alpha["package"], "calpha")
        self.assertEqual(
            beta,
            {
                "package": "cbeta",
                "ffi": "crates/beta",
                "module": "CBeta",
                "prefix": "beta_",
                "umbrella": False,
            },
        )

    def test_optional_native_configuration_does_not_run_the_generator(self):
        (self.root / "sdk-tooling.toml").unlink()

        c_headers.prepare_generated(self.root)
        with self.assertRaisesRegex(ValueError, "sdk-tooling.toml"):
            main(["c-headers", "check"])

        self.tool.assert_not_called()
        self.generator.assert_not_called()

    def test_windows_stages_only_declared_headers(self):
        portable, windows = self.write_windows_bindings()
        extra = self.write("crates/ffi/include/windows/old.h", b"void alpha_old(void);\n")
        native = ffi_product(self.root, "alpha")

        staged = _stage_c_headers(
            native,
            self.root / "retained",
            self.root / "candidate",
            hashes([portable, windows, extra], self.root),
        )
        self.assertEqual(set(staged), {"include/alpha.h", "include/windows/alpha_windows.h"})
        self.assertFalse((self.root / "candidate/include/windows/old.h").exists())

        (native.ffi / "cbindgen-windows.toml").unlink()
        self.assertEqual(ffi_product(self.root, "alpha").abi_headers(windows=True), [portable])

    def test_windows_rejects_missing_or_linked_declared_header(self):
        _, header = self.write_windows_bindings()
        native = ffi_product(self.root, "alpha")
        original = header.with_name("retained.h")
        header.rename(original)
        with self.assertRaisesRegex(ValueError, "ordinary file: .*alpha_windows.h"):
            native.abi_headers(windows=True)
        symlink_or_skip(self, header, original)
        with self.assertRaisesRegex(ValueError, "ordinary file: .*alpha_windows.h"):
            native.abi_headers(windows=True)

    def test_selected_framework_does_not_load_an_unselected_builder(self):
        with patch("sdk_tooling.xcframework.XcframeworkBuilder") as builder:
            self.assertIs(xcframework(self.root, "alpha"), builder.return_value)
        builder.assert_called_once()
        self.assertEqual(builder.call_args.kwargs["symbol_prefix"], "alpha_")

    def test_automatic_generation_requires_source_generation_for_every_product(self):
        manifest = self.root / "crates/beta/Cargo.toml"
        manifest.write_bytes(
            manifest.read_bytes().replace(b"generated = true", b"generated = false")
        )
        header = self.write("crates/beta/include/beta.h", b"retained header\n")

        with self.assertRaisesRegex(ValueError, "Declare generated = true"):
            c_headers.prepare_generated(self.root)

        self.tool.assert_not_called()
        self.generator.assert_not_called()
        self.assertFalse((self.root / "crates/ffi/include").exists())
        self.assertEqual(header.read_bytes(), b"retained header\n")

    def test_xcframework_verify_checks_generated_declarations_once_before_native_verification(self):
        self.generator.side_effect = [
            CompletedProcess([], 1, b"", b"Generated declarations differ\n"),
            self.generator.return_value,
        ]
        command = ["xcframework", "--verify", "--product", "alpha"]

        with patch("sdk_tooling.xcframework.xcframework") as builder:
            with self.assertRaisesRegex(ValueError, "Generated declarations differ"):
                main(command)
            builder.assert_not_called()
            self.generator.assert_called_once()
            self.assertIn("--verify", self.generator.call_args.args[2])

            self.assertEqual(main(command), 0)
            builder.assert_called_once_with(self.root, "alpha")
            builder.return_value.verify.assert_called_once()
            inspector = builder.return_value.verify.call_args.kwargs["inspector"]
            self.assertTrue(callable(inspector.inspect_c_header))

        self.assertEqual(self.generator.call_count, 2)
        self.assertIn("--verify", self.generator.call_args.args[2])

    def test_xcframework_ensure_reuses_only_verified_outputs(self):
        with patch("sdk_tooling.xcframework.xcframework") as select:
            product = select.return_value
            product.module = "CAlpha"
            product.artifact = self.root / "Artifacts/CAlpha.xcframework"
            product.receipt = self.root / "Artifacts/native-build.json"
            with (
                patch.object(
                    product, "verify", side_effect=[FileNotFoundError(), None, ValueError("stale")]
                ) as verify,
                patch.object(product, "build") as build,
            ):
                command = ["xcframework", "--ensure", "--product", "alpha"]
                self.assertEqual(main(command), 0)
                self.assertEqual(main(command), 0)
                self.assertEqual(main(command), 0)
            self.assertEqual(verify.call_count, 3)
            self.assertEqual(build.call_count, 2)

            product.artifact.parent.mkdir()
            symlink_or_skip(self, product.receipt, self.root / "outside.json")
            with self.assertRaisesRegex(ValueError, "ordinary local paths"):
                main(command)

    def test_xcframework_builds_share_one_archive_index(self):
        products = {"alpha": Mock(), "beta": Mock()}
        compiler = str(self.root / "toolchain" / "rustc")
        with (
            patch("sdk_tooling.xcframework.xcframeworks", return_value=products),
            patch("sdk_tooling.__main__.os", Mock(environ={"CARGO_BUILD_RUSTC": compiler})),
            patch("sdk_tooling.rust_tools.shutil.which", return_value=compiler),
        ):
            self.assertEqual(main(["xcframework"]), 0)

        options = products["alpha"].build.call_args.kwargs
        self.assertIsInstance(options["archive_index"], RegistryArchiveIndex)
        self.assertEqual(products["alpha"].build.call_args.args, ({"RUSTC": compiler},))
        products["beta"].build.assert_called_once_with({"RUSTC": compiler}, **options)
