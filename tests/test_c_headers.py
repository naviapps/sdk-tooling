"""Check reproducible C declarations and module maps using controlled generator output."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from sdk_tooling import c_abi, c_headers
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
        self.tool = self.enterContext(
            patch.object(c_headers.quality, "tool", return_value="pinned-cbindgen")
        )
        self.generator = self.enterContext(patch.object(c_abi.subprocess, "check_output"))
        self.generator.return_value = b"void fixture_run(void);\n"
        self.metadata = self.enterContext(
            patch.object(
                c_headers.subprocess,
                "run",
                side_effect=lambda _command, *, stdout, **_: stdout.write(
                    b'{"version": 1, "packages": []}\n'
                ),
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
            self.write(f"{directory}/cbindgen.toml", b'language = "C"\n')
            self.write(f"{directory}/src/lib.rs", b"")
        self.write("crates/ffi/cbindgen-windows.toml", b'language = "C"\n')
        self.write("crates/ffi/src/windows.rs", b"")

    def write(self, relative, contents):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def test_generates_portable_header_windows_header_and_module_map_for_selected_product(self):
        self.generator.side_effect = [
            b"void alpha_run(void);\n",
            b"void alpha_windows_run(void);\r\n",
        ]
        self.assertEqual(main(["c-headers", "generate", "--product", "alpha"]), 0)
        self.tool.assert_called_once_with(self.root, "cbindgen", "cargo:cbindgen", env=None)
        self.assertEqual(
            (self.root / "crates/ffi/include/alpha.h").read_bytes(),
            b"void alpha_run(void);\n",
        )
        self.assertEqual(
            (self.root / "crates/ffi/include/windows/alpha_windows.h").read_bytes(),
            b"void alpha_windows_run(void);\n",
        )
        self.assertEqual(
            (self.root / "crates/ffi/module.modulemap").read_bytes(),
            b'framework module CAlpha {\n  umbrella header "alpha.h"\n  export *\n}\n',
        )
        self.assertFalse((self.root / "crates/beta/include").exists())
        self.assertFalse((self.root / "crates/beta/module.modulemap").exists())

    def test_windows_stages_only_declared_headers(self):
        c_headers.prepare_generated(self.root, product="alpha")
        portable = self.root / "crates/ffi/include/alpha.h"
        windows = self.root / "crates/ffi/include/windows/alpha_windows.h"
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
        c_headers.prepare_generated(self.root, product="alpha")
        native = ffi_product(self.root, "alpha")
        header = native.ffi / "include/windows/alpha_windows.h"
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

    def test_stages_headers_and_checks_the_installed_framework(self):
        crate = self.root / "crates/ffi"
        portable_header = b"void alpha_run(void);\n"
        windows_header = b"void alpha_windows_run(void);\n"
        module_map = b'framework module CAlpha {\n  umbrella header "alpha.h"\n  export *\n}\n'

        def invoke(command, **_):
            if Path(command[-1]).name == "windows.rs":
                return windows_header
            return portable_header

        self.generator.side_effect = invoke
        c_headers.prepare_generated(self.root, product="alpha")
        self.assertFalse((self.root / "crates/beta/include").exists())
        staged = crate
        self.assertEqual((staged / "include/alpha.h").read_bytes(), portable_header)
        self.assertEqual((staged / "include/windows/alpha_windows.h").read_bytes(), windows_header)
        self.assertEqual((staged / "module.modulemap").read_bytes(), module_map)

        framework = "Artifacts/CAlpha.xcframework/macos-arm64_x86_64/CAlpha.framework/Versions/A"
        header_path = self.write(f"{framework}/Headers/alpha.h", portable_header)
        module_path = self.write(f"{framework}/Modules/module.modulemap", module_map)
        (staged / "include/alpha.h").write_bytes(b"stale staged header\n")
        self.assertEqual(main(["c-headers", "check", "--product", "alpha"]), 0)
        self.assertEqual((staged / "include/alpha.h").read_bytes(), portable_header)

        header_path.write_bytes(b"stale header\n")
        module_path.write_bytes(b"stale module map\n")
        (staged / "include/alpha.h").unlink()
        with self.assertRaises(ValueError) as error:
            main(["c-headers", "check", "--product", "alpha"])

        self.assertIn("Headers/alpha.h", str(error.exception))
        self.assertIn("Modules/module.modulemap", str(error.exception))
        self.assertEqual(header_path.read_bytes(), b"stale header\n")
        self.assertEqual(module_path.read_bytes(), b"stale module map\n")
        self.assertFalse((crate / "include/alpha.h").exists())
        self.assertEqual((crate / "module.modulemap").read_bytes(), module_map)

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

    def test_xcframework_verify_compares_and_stages_generated_headers_once(self):
        crate = self.root / "crates/ffi"
        portable = b"void alpha_run(void);\n"
        windows = b"void alpha_windows_run(void);\n"
        self.generator.side_effect = [portable, windows, portable, windows]
        framework = "Artifacts/CAlpha.xcframework/macos-arm64_x86_64/CAlpha.framework/Versions/A"
        installed = self.write(f"{framework}/Headers/alpha.h", b"stale header\n")
        self.write(
            f"{framework}/Modules/module.modulemap",
            b'framework module CAlpha {\n  umbrella header "alpha.h"\n  export *\n}\n',
        )
        command = ["xcframework", "--verify", "--product", "alpha"]

        with patch("sdk_tooling.xcframework.xcframework") as builder:
            with self.assertRaisesRegex(ValueError, "Headers/alpha.h"):
                main(command)
            builder.assert_not_called()
            self.assertFalse((crate / "include").exists())
            self.assertEqual(self.generator.call_count, 2)

            installed.write_bytes(portable)
            self.assertEqual(main(command), 0)
            builder.assert_called_once_with(self.root, "alpha")
            builder.return_value.verify.assert_called_once()
            inspector = builder.return_value.verify.call_args.kwargs["inspector"]
            self.assertTrue(callable(inspector.inspect_c_header))

        self.assertEqual(self.generator.call_count, 4)
        self.assertEqual((crate / "include/alpha.h").read_bytes(), portable)
        self.assertEqual((crate / "include/windows/alpha_windows.h").read_bytes(), windows)
        self.assertEqual(installed.read_bytes(), portable)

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
            product.receipt.symlink_to(self.root / "outside.json")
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

    def test_late_generator_failure_preserves_all_existing_outputs(self):
        self.write("crates/ffi/cbindgen.toml", b'language = "C"\n[parse]\nparse_deps = true\n')
        header = self.write("crates/ffi/include/alpha.h", b"old header\n")
        module_map = self.write("crates/ffi/module.modulemap", b"old module map\n")
        self.generator.side_effect = [
            b"void alpha_run(void);\n",
            b"void alpha_windows_run(void);\n",
            subprocess.CalledProcessError(1, ["pinned-cbindgen"]),
        ]

        with self.assertRaises(RuntimeError) as error:
            main(["c-headers", "generate"])

        self.assertIsInstance(error.exception.__cause__, subprocess.CalledProcessError)
        metadata = Path(self.generator.call_args_list[0].args[0][-1])
        self.assertFalse(metadata.parent.exists())
        self.assertEqual(header.read_bytes(), b"old header\n")
        self.assertEqual(module_map.read_bytes(), b"old module map\n")
        self.assertFalse((self.root / "crates/ffi/include/windows/alpha_windows.h").exists())
        self.assertFalse((self.root / "crates/beta/include").exists())

    def test_nondirectory_output_parent_preserves_all_existing_outputs(self):
        header = self.write("crates/ffi/include/alpha.h", b"old header\n")
        module_map = self.write("crates/ffi/module.modulemap", b"old module map\n")
        obstruction = self.write("crates/ffi/include/windows", b"not a directory\n")
        self.generator.return_value = b"void alpha_run(void);\n"

        with self.assertRaises(ValueError):
            main(["c-headers", "generate", "--product", "alpha"])

        self.assertEqual(header.read_bytes(), b"old header\n")
        self.assertEqual(module_map.read_bytes(), b"old module map\n")
        self.assertEqual(obstruction.read_bytes(), b"not a directory\n")

    def test_dependent_headers_share_one_locked_workspace_metadata_snapshot(self):
        configurations = {
            self.write(
                f"crates/{name}/cbindgen.toml", b'language = "C"\n[parse]\nparse_deps = true\n'
            ): package
            for name, package in (("ffi", "calpha"), ("beta", "cbeta"))
        }
        metadata = b'{"version": 1, "packages": []}\n'
        metadata_files = []

        def invoke(command, *, cwd):
            self.assertEqual(cwd, self.root)
            command = list(map(str, command))
            config = Path(command[2])
            if config.name == "cbindgen-windows.toml":
                self.assertEqual(command[3:], [str(self.root / "crates/ffi/src/windows.rs")])
                return b"void windows_run(void);\n"
            package = configurations[config]
            self.assertEqual(command[3:-1], ["--crate", package, "--metadata"])
            path = Path(command[-1])
            self.assertEqual(path.read_bytes(), metadata)
            metadata_files.append(path)
            return f"void {package}_run(void);\n".encode()

        self.generator.side_effect = invoke

        self.assertEqual(main(["c-headers", "generate"]), 0)

        self.assertEqual(self.generator.call_count, 3)
        self.metadata.assert_called_once()
        self.assertEqual(
            self.metadata.call_args.args[0],
            ["cargo", "metadata", "--locked", "--all-features", "--format-version", "1"],
        )
        self.assertTrue(self.metadata.call_args.kwargs["check"])
        self.assertEqual(len(metadata_files), 2)
        self.assertEqual(metadata_files[0], metadata_files[1])
        self.assertFalse(metadata_files[0].exists())
        self.assertEqual(
            (self.root / "crates/ffi/include/alpha.h").read_bytes(), b"void calpha_run(void);\n"
        )
        self.assertEqual(
            (self.root / "crates/beta/include/beta.h").read_bytes(), b"void cbeta_run(void);\n"
        )
        self.assertEqual(
            (self.root / "crates/beta/module.modulemap").read_bytes(),
            b'framework module CBeta {\n  header "beta.h"\n  export *\n}\n',
        )

    def test_target_only_dependency_metadata_keeps_portable_headers_unfiltered(self):
        base = b'language = "C"\n[parse]\nparse_deps = true\n'
        self.write("crates/ffi/cbindgen.toml", b"only_target_dependencies = true\n" + base)
        self.write("crates/beta/cbindgen.toml", base)
        self.generator.return_value = b"void fixture_run(void);\n"
        windows = "x86_64-pc-windows-msvc"
        for env, target in (({}, "host-tuple"), ({"TARGET": windows}, windows)):
            with self.subTest(target=target), patch.dict(os.environ, env, clear=True):
                self.metadata.reset_mock()
                self.assertEqual(main(["c-headers", "generate"]), 0)
                arguments = [call.args[0][6:] for call in self.metadata.call_args_list]
                self.assertEqual(arguments, [["--filter-platform", target], []])
