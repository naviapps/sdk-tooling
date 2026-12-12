import tempfile
import unittest
from pathlib import Path

from sdk_tooling import c_headers, native_plan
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
                f'bundle-identifier = "org.example.{name}"\n',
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
        source = '[package]\nname = "beta"\n'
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
        self.assertFalse(c_headers.has_generated_products(self.root))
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
