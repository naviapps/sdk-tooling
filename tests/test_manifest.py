"""Verify SDK declarations and their checkout ownership."""

import tempfile
import unittest
from pathlib import Path

from sdk_tooling.manifest import MANIFEST, read_section


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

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
