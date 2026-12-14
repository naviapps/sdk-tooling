import tempfile
import unittest
from pathlib import Path

from filesystem_fixtures import symlink_or_skip

from sdk_tooling import c_headers, manifest, native_plan
from sdk_tooling.xcframework import xcframework, xcframeworks


class NativePlanTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary).resolve()
        (self.root / "ThirdParty").mkdir()
        (self.root / "rust-toolchain.toml").write_text(
            '[toolchain]\nchannel = "1.99.1"\n', encoding="utf-8"
        )
        for name in ("alpha", "beta"):
            ffi = self.root / "crates" / name
            ffi.mkdir(parents=True)
            (ffi / "Cargo.toml").write_text(
                f'[package]\nname = "{name}"\n[package.metadata.xcframework]\n'
                f'bundle-identifier = "org.example.{name}"\n[package.metadata.c-bindings]\n'
                f'module = "C{name}"\ngenerated = true\n',
                encoding="utf-8",
            )
            (ffi / "include").mkdir()
            (ffi / "include/example.h").write_text("", encoding="utf-8")
            (ffi / "module.modulemap").write_text(
                f'module C{name} {{ header "example.h" }}\n', encoding="utf-8"
            )

    def write_specs(self, receipt):
        (self.root / "sdk-tooling.toml").write_text(
            f"""[[native.artifacts]]
id = "alpha"
ffi = "crates/alpha"
symbol_prefix = "alpha_"
minimum_macos = "26.0"
receipt = "alpha.json"

[[native.artifacts]]
id = "beta"
ffi = "crates/beta"
symbol_prefix = "beta_"
minimum_macos = "26.0"
receipt = "{receipt}"
""",
            encoding="utf-8",
        )

    def test_each_declarative_product_uses_its_own_framework_and_receipt(self):
        self.write_specs("beta.json")
        products = xcframeworks(self.root)
        self.assertEqual(list(products), ["alpha", "beta"])
        selected = xcframework(self.root, "beta")
        self.assertEqual(selected.artifact.name, "Cbeta.xcframework")
        self.assertEqual(selected.receipt.name, "beta.json")
        self.assertEqual(selected.configuration["specification"], "sdk-tooling.toml")
        with self.assertRaisesRegex(ValueError, "Select one"):
            xcframework(self.root)

    def test_rejects_an_overlapping_publication_before_building(self):
        self.write_specs("alpha.json")
        with self.assertRaisesRegex(ValueError, "distinct receipt"):
            xcframeworks(self.root)

    def test_rejects_malformed_or_case_aliased_bundle_identifiers(self):
        self.write_specs("beta.json")
        beta = self.root / "crates/beta/Cargo.toml"
        source = '[package]\nname = "beta"\n[package.metadata.c-bindings]\nmodule = "Cbeta"\n'
        beta.write_text(source)
        with self.assertRaisesRegex(ValueError, "Declare bundle-identifier"):
            xcframeworks(self.root)
        source += "[package.metadata.xcframework]\nbundle-identifier = "
        for invalid in ('""', '"org.example.bad_id"', '"org..example"', "false"):
            with self.subTest(invalid=invalid):
                beta.write_text(source + invalid + "\n")
                with self.assertRaisesRegex(ValueError, "XCFramework bundle identifier"):
                    xcframeworks(self.root)
        beta.write_text(source + '"ORG.example.alpha"\n')
        with self.assertRaisesRegex(ValueError, "distinct bundle identifiers"):
            xcframeworks(self.root)

    def test_manifest_can_omit_native(self):
        (self.root / "sdk-tooling.toml").write_text("[checks]\n", encoding="utf-8")
        self.assertEqual(c_headers.generated_declarations(self.root), (self.root, []))
        with self.assertRaisesRegex(ValueError, r"Declare \[native\]"):
            xcframeworks(self.root)

    def test_ffi_product_selection_does_not_depend_on_macos_options(self):
        self.write_specs("alpha.json")
        recipe = self.root / "sdk-tooling.toml"
        recipe.write_text(recipe.read_text().replace('minimum_macos = "26.0"\n', ""))
        beta = native_plan.ffi_product(self.root, "beta")
        self.assertEqual(beta.package, "beta")
        self.assertEqual(beta.headers, [self.root / "crates/beta/include/example.h"])
        self.assertIn("sdk-tooling.toml#native", beta._source_hashes([]))
        with self.assertRaisesRegex(ValueError, "minimum macOS"):
            xcframeworks(self.root)

    def write_snapshot_metadata(self):
        self.write_specs("beta.json")
        (self.root / "Cargo.toml").write_text(
            '[workspace.dependencies]\nrenamed = { package = "core", path = "crates/core" }\n'
        )
        core = self.root / "crates/core"
        core.mkdir()
        (core / "Cargo.toml").write_text('[package]\nname = "core"\n[lib]\npath = "core.rs"\n')
        (core / "core.rs").touch()
        for crate, dependency in (("alpha", "workspace = true"), ("beta", 'path = "../core"')):
            ffi = self.root / "crates" / crate
            (ffi / "src").mkdir()
            (ffi / "src/lib.rs").touch()
            cargo = ffi / "Cargo.toml"
            with cargo.open("a", encoding="utf-8") as stream:
                stream.write(
                    f"[dependencies]\nrenamed = {{ {dependency} }}\n"
                    'optional = { path = "../absent", optional = true }\n'
                    "[target.'cfg(windows)'.dependencies]\n"
                    'windows = { path = "../windows" }\n'
                )

    def test_snapshot_uses_only_committed_declarations_and_crate_sources(self):
        self.write_snapshot_metadata()
        for name in ("alpha", "beta"):
            (self.root / f"crates/{name}/module.modulemap").unlink()
        products = manifest.macos_artifacts(self.root)
        self.assertEqual(
            [(p.module, p.bundle, p.receipt, p.ffi, p.source_paths) for p in products],
            [
                (
                    f"C{name}",
                    f"C{name}.xcframework",
                    f"{name}.json",
                    f"crates/{name}",
                    (f"crates/{name}/src/lib.rs", "crates/core/core.rs"),
                )
                for name in ("alpha", "beta")
            ],
        )
        self.assertFalse((self.root / "Artifacts").exists())
        self.assertFalse((self.root / ".git").exists())

    def test_snapshot_rejects_unavailable_or_linked_cargo_manifest(self):
        self.write_snapshot_metadata()
        cargo = self.root / "crates/alpha/Cargo.toml"
        sibling = cargo.with_name("saved.toml")
        cargo.rename(sibling)
        with self.assertRaisesRegex(ValueError, "Expected an ordinary Cargo.toml"):
            manifest.macos_artifacts(self.root)
        symlink_or_skip(self, cargo, sibling)
        with self.assertRaisesRegex(ValueError, "Expected an ordinary Cargo.toml"):
            manifest.macos_artifacts(self.root)

    def test_snapshot_rejects_case_aliases_and_unsafe_paths(self):
        self.write_snapshot_metadata()
        self.write_specs("ALPHA.json")
        with self.assertRaisesRegex(ValueError, "distinct receipt"):
            manifest.macos_artifacts(self.root)
        self.write_specs("C:beta.json")
        with self.assertRaisesRegex(ValueError, "receipt filename"):
            manifest.macos_artifacts(self.root)
        self.write_specs("beta.json")
        cargo = self.root / "crates/beta/Cargo.toml"
        source = cargo.read_text()
        cargo.write_text(source.replace('"Cbeta"', '"CALPHA"'))
        with self.assertRaisesRegex(ValueError, "distinct module"):
            manifest.macos_artifacts(self.root)
        cargo.write_text(source.replace('"Cbeta"', '"invalid/module"'))
        with self.assertRaisesRegex(ValueError, "Declare a Swift module name"):
            manifest.macos_artifacts(self.root)
        cargo.write_text(source.replace('"../core"', '"../../../outside"'))
        with self.assertRaisesRegex(ValueError, "Cargo source must be inside the SDK"):
            manifest.macos_artifacts(self.root)

    def test_producer_rejects_stale_generated_module_names(self):
        self.write_snapshot_metadata()
        cargo = self.root / "crates/beta/Cargo.toml"
        cargo.write_text(cargo.read_text().replace('"Cbeta"', '"CNew"'))
        with self.assertRaisesRegex(ValueError, "generated XCFramework module map differs"):
            xcframework(self.root, "beta")
