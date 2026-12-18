import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from sdk_tooling.macos_cache import MacOSFrameworkCache

PACKAGE = "sdk"
PRODUCTS = (("CExample.xcframework", "example.build.json"),)
REVISION = "1" * 40
KEY = "a" * 64


@unittest.skipUnless(os.name == "posix", "macOS cache uses POSIX directory ownership")
class MacOSFrameworkCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.checkout = self.root / "sdk"
        self.checkout.mkdir()
        self.destination = self.checkout / "Artifacts"
        self.directory = self.root / "cache"
        self.environment = {"PATH": "/usr/bin"}
        self.producer = Mock(root=self.checkout)
        self.producer.selected_environment.return_value = self.environment
        self.producer.verify.return_value = True
        self.producer.ensure.side_effect = lambda **_: self.destination.mkdir()
        self.cache = MacOSFrameworkCache(self.directory)
        self.tool = self.enterContext(patch("sdk_tooling.macos_cache._CacheTool"))
        self.run_tool = self.tool.return_value.run
        self.run_tool.return_value = json.dumps({"key": KEY, "installed": None})

    def prepare(self, *, verify_source=lambda: True):
        return self.cache.prepare(
            self.producer, PACKAGE, REVISION, PRODUCTS, verify_source=verify_source
        )

    def restore(self):
        self.destination.mkdir()
        info = self.destination.stat()
        self.run_tool.return_value = json.dumps(
            {"key": KEY, "installed": {"device": info.st_dev, "inode": info.st_ino}}
        )

    def test_cold_build_reuses_the_helper_for_publication(self):
        self.assertTrue(self.prepare())
        self.producer.ensure.assert_called_once_with(available=False)
        self.tool.assert_called_once_with(
            self.directory, self.producer, PACKAGE, REVISION, PRODUCTS, self.environment
        )
        self.assertEqual(
            self.run_tool.mock_calls,
            [call(self.environment), call(self.environment, expected_key=KEY)],
        )

    def test_warm_restore_uses_the_selected_toolchain_for_pinned_verification(self):
        self.run_tool.side_effect = lambda *_: self.restore() or self.run_tool.return_value
        self.assertTrue(self.prepare())
        self.producer.selected_environment.assert_called_once_with()
        self.producer.verify.assert_called_once_with(check=False, env=self.environment)
        self.producer.ensure.assert_not_called()
        self.run_tool.assert_called_once_with(self.environment)

    def test_rejected_restore_is_rebuilt_and_published(self):
        def cache_request(*_, expected_key=None):
            if expected_key is None:
                self.restore()
            return self.run_tool.return_value

        self.run_tool.side_effect = cache_request
        self.producer.verify.return_value = False
        self.assertTrue(self.prepare())
        self.producer.ensure.assert_called_once_with(available=False)
        self.run_tool.assert_called_with(self.environment, expected_key=KEY)

    def test_rejected_restore_does_not_remove_a_replacement_directory(self):
        self.run_tool.side_effect = lambda *_: self.restore() or self.run_tool.return_value

        def replace(**_):
            self.destination.rename(self.checkout / "old")
            self.destination.mkdir()
            return False

        self.producer.verify.side_effect = replace
        with self.assertRaisesRegex(ValueError, "artifacts changed"):
            self.prepare()
        self.assertTrue(self.destination.is_dir())
        self.producer.ensure.assert_not_called()

    def test_source_must_still_match_after_the_build(self):
        self.assertFalse(self.prepare(verify_source=lambda: False))
        self.tool.assert_not_called()
        self.assertTrue(self.prepare(verify_source=Mock(side_effect=[True, False])))
        self.run_tool.assert_called_once_with(self.environment)

    def test_unavailable_helper_uses_normal_preparation(self):
        self.tool.side_effect = RuntimeError("helper unavailable")
        self.assertFalse(self.prepare())
        self.producer.ensure.assert_not_called()

    def test_cache_path_inside_the_producer_checkout_uses_normal_preparation(self):
        self.cache.directory = self.checkout / "cache"
        self.assertFalse(self.prepare())
        self.tool.assert_not_called()

    def test_ordinary_existing_outputs_use_normal_preparation(self):
        self.destination.mkdir()
        self.assertFalse(self.prepare())
        self.tool.assert_not_called()
