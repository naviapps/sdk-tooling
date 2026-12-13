"""Check reproducible C declarations and module maps using controlled generator output."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sdk_tooling import c_abi, c_headers
from sdk_tooling.__main__ import main
from sdk_tooling.xcframework import xcframework


class CAbiTests(unittest.TestCase):
    def test_abi_version_requires_one_uint32_literal(self):
        macro = "FIXTURE_ABI_VERSION"
        header = b"\t# define\tFIXTURE_ABI_VERSION\t4294967295u\t\r\n"
        self.assertEqual(c_abi.abi_version(header, macro), 0xFFFF_FFFF)
        for invalid in (
            b"#define FIXTURE_ABI_VERSION 4294967296\n",
            b"#define FIXTURE_ABI_VERSION 0\n",
            b'#define FIXTURE_ABI_VERSION 7 "string"\n',
            header + b"#define FIXTURE_ABI_VERSION expression\n",
            b"/*\n#define FIXTURE_ABI_VERSION 7\n*/\n",
        ):
            with self.subTest(header=invalid), self.assertRaisesRegex(ValueError, macro):
                c_abi.abi_version(invalid, macro)

    def test_export_requires_a_nonempty_suffix_and_ignores_literals(self):
        header = (
            b'#define URL "https://example.test/fixture_hidden()"\n'
            b"void fixture_(void);\n"
            b"void fixture_public(void);\n"
        )
        self.assertEqual(c_abi.function_names(header, "fixture_"), {"fixture_public"})


class CHeaderTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="C headers "))
        self.root = Path(directory).resolve()
        self.enterContext(patch.object(Path, "cwd", return_value=self.root))
        self.tool = self.enterContext(
            patch.object(c_headers.quality, "tool", return_value="pinned-cbindgen")
        )
        self.generator = self.enterContext(patch.object(c_abi.subprocess, "check_output"))
        self.metadata = self.enterContext(
            patch.object(
                c_headers.subprocess,
                "run",
                side_effect=lambda _command, *, stdout, **_: stdout.write(
                    b'{"version": 1, "packages": []}\n'
                ),
            )
        )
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
                    f'[package.metadata.c-bindings]\nmodule = "{module}"\n{umbrella}'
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
        self.tool.assert_called_once_with(self.root, "cbindgen", "cargo:cbindgen")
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

    def test_selected_framework_does_not_load_an_unselected_builder(self):
        with patch("sdk_tooling.xcframework.XcframeworkBuilder") as builder:
            self.assertIs(xcframework(self.root, "alpha"), builder.return_value)
        builder.assert_called_once()
        self.assertEqual(builder.call_args.kwargs["symbol_prefix"], "alpha_")

    def test_check_reports_stale_or_missing_output_without_writing(self):
        self.generator.return_value = b"void beta_run(void);\n"
        header = self.write("crates/beta/include/beta.h", b"stale header\n")
        module_map = self.root / "crates/beta/module.modulemap"

        with self.assertRaises(ValueError) as error:
            main(["c-headers", "check", "--product", "beta"])

        message = str(error.exception)
        self.assertIn("crates/beta/include/beta.h", message)
        self.assertIn("crates/beta/module.modulemap", message)
        self.assertIn("c-headers generate", message)
        self.assertEqual(header.read_bytes(), b"stale header\n")
        self.assertFalse(module_map.exists())
        self.assertEqual(main(["c-headers", "generate", "--product", "beta"]), 0)
        self.assertEqual(
            module_map.read_bytes(),
            b'framework module CBeta {\n  header "beta.h"\n  export *\n}\n',
        )
        self.assertEqual(main(["c-headers", "check", "--product", "beta"]), 0)

    def test_generated_mode_stages_headers_and_checks_the_installed_framework(self):
        crate = self.root / "crates/ffi"
        manifest = crate / "Cargo.toml"
        manifest.write_bytes(manifest.read_bytes() + b"generated = true\n")
        portable_header = b"void alpha_run(void);\n"
        windows_header = b"void alpha_windows_run(void);\n"
        module_map = b'framework module CAlpha {\n  umbrella header "alpha.h"\n  export *\n}\n'

        def invoke(command, **_):
            if Path(command[-1]).name == "windows.rs":
                return windows_header
            return portable_header

        self.generator.side_effect = invoke
        self.assertTrue(c_headers.has_generated_products(self.root))
        with patch.object(c_headers, "_package", wraps=c_headers._package) as read_package:
            c_headers.prepare_generated(self.root)
        self.assertEqual(
            [call.args[0] for call in read_package.call_args_list],
            [crate, self.root / "crates/beta"],
        )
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

    def test_automatic_generation_skips_handwritten_headers(self):
        self.assertFalse(c_headers.has_generated_products(self.root))
        c_headers.prepare_generated(self.root)
        c_headers.prepare_generated(self.root, verify=True)
        self.tool.assert_not_called()
        self.generator.assert_not_called()

    def test_archive_planning_repairs_generated_maps_without_rendering_headers(self):
        manifest = self.root / "crates/ffi/Cargo.toml"
        manifest.write_bytes(manifest.read_bytes() + b"generated = true\n")
        generated = self.write("crates/ffi/module.modulemap", b"stale ignored map\n")
        handwritten = self.write("crates/beta/module.modulemap", b"handwritten module\n")
        header = self.write("crates/ffi/include/alpha.h", b"header for the producer to verify\n")

        c_headers.prepare_module_maps(self.root)

        self.assertEqual(
            generated.read_bytes(),
            b'framework module CAlpha {\n  umbrella header "alpha.h"\n  export *\n}\n',
        )
        self.assertEqual(handwritten.read_bytes(), b"handwritten module\n")
        self.assertEqual(header.read_bytes(), b"header for the producer to verify\n")
        self.tool.assert_not_called()
        self.generator.assert_not_called()

    def test_xcframework_verify_compares_and_stages_generated_headers_once(self):
        crate = self.root / "crates/ffi"
        manifest = crate / "Cargo.toml"
        manifest.write_bytes(manifest.read_bytes() + b"generated = true\n")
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
            builder.return_value.verify.assert_called_once_with()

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
