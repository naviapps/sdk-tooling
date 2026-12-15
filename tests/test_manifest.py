"""Verify SDK declarations and their checkout ownership."""

import ast
import json
import sys
import tempfile
import unittest
from pathlib import Path

from sdk_tooling import runtime_notices
from sdk_tooling.manifest import MANIFEST, read_section

RUNTIME_NOTICE_ROLES = {
    "rust-copyright": "COPYRIGHT",
    "rust-license-apache": "LICENSE-APACHE",
    "rust-license-mit": "LICENSE-MIT",
}


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_native_catalog_sources_are_standalone(self):
        repository = Path(__file__).resolve().parents[1]
        catalog = json.loads((repository / "sdk_tooling/native-sources.json").read_bytes())
        for role, relative in catalog.items():
            with self.subTest(role=role):
                path = repository / relative
                self.assertEqual(path.resolve(strict=True), path)
                source = path.read_bytes()
                self.assertTrue(source)
                if path.suffix == ".rs" or role in RUNTIME_NOTICE_ROLES:
                    continue
                self.assertEqual(path.suffix, ".py")
                for node in ast.walk(ast.parse(source, filename=str(path))):
                    if isinstance(node, ast.ImportFrom):
                        self.assertEqual(node.level, 0)
                        self.assertIn(node.module.split(".")[0], sys.stdlib_module_names)
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertIn(alias.name.split(".")[0], sys.stdlib_module_names)

    def test_native_catalog_notice_roles_match_the_reviewed_runtime_originals(self):
        repository = Path(__file__).resolve().parents[1]
        catalog = json.loads((repository / "sdk_tooling/native-sources.json").read_bytes())
        for role, name in RUNTIME_NOTICE_ROLES.items():
            with self.subTest(role=role):
                path = repository / catalog[role]
                self.assertEqual(path.name, name)
                self.assertEqual(path.parent.parent, repository / "sdk_tooling/rust-notices")
                manifest, _ = runtime_notices.read_provenance(
                    path.parent / "provenance.json", path.parent.name
                )
                runtime_notices.verified_notice(path.read_bytes(), manifest, name)

    def test_missing_manifest_allows_only_optional_sections(self):
        self.assertIsNone(read_section(self.root, "checks", required=False))
        with self.assertRaisesRegex(ValueError, r"sdk-tooling\.toml"):
            read_section(self.root, "checks")

    def test_manifest_selects_each_declared_section(self):
        (self.root / MANIFEST).write_text(
            '[[native.artifacts]]\nid = "sample"\n[checks.swift]\nexecutable = "Example"\n',
            encoding="utf-8",
        )
        self.assertEqual(read_section(self.root, "native"), {"artifacts": [{"id": "sample"}]})
        self.assertEqual(read_section(self.root, "checks"), {"swift": {"executable": "Example"}})
        self.assertIsNone(read_section(self.root, "distribution", required=False))
        with self.assertRaisesRegex(ValueError, r"Declare \[distribution\]"):
            read_section(self.root, "distribution")

    def test_invalid_sections_fail_even_when_optional(self):
        config = self.root / MANIFEST
        for contents in ('checks = "invalid"\n', "[chekcs]\n"):
            with self.subTest(contents=contents):
                config.write_text(contents, encoding="utf-8")
                with self.assertRaises(ValueError):
                    read_section(self.root, "checks", required=False)

    def test_optional_manifest_still_rejects_a_link(self):
        target = self.root / "settings.toml"
        target.write_text("[checks]\n", encoding="utf-8")
        try:
            (self.root / MANIFEST).symlink_to(target)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                self.skipTest("Windows denied symlink creation (WinError 1314)")
            raise
        with self.assertRaisesRegex(ValueError, r"ordinary sdk-tooling\.toml"):
            read_section(self.root, "checks", required=False)
