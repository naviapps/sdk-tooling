import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from sdk_tooling import artifacts, macos_framework
from sdk_tooling.macos_cache import MacOSFrameworkCache

PACKAGE = "sdk"
PRODUCTS = (
    ("CRecognition.xcframework", "recognition.build.json"),
    ("CRendering.xcframework", "rendering.build.json"),
)
LIBRARY = Path(PRODUCTS[0][0]) / "Versions/A/library"
RECEIPT = PRODUCTS[0][1]
KEY = "a" * 64


@unittest.skipUnless(os.name == "posix", "macOS cache uses POSIX directory ownership")
class MacOSFrameworkCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.root / "first-checkout" / "Artifacts"
        self.destination = self.root / "fresh-checkout" / "Artifacts"
        self.destination.parent.mkdir()
        self.cache = MacOSFrameworkCache(
            self.root / "cache",
            key=Mock(return_value=KEY),
            artifacts=artifacts,
            framework=macos_framework,
        )
        self.slot = self.cache.directory / PACKAGE
        for bundle, receipt in PRODUCTS:
            root = self.source / bundle
            library = root / "Versions/A/library"
            library.parent.mkdir(parents=True)
            library.write_bytes(bundle.encode())
            (root / "Versions/Current").symlink_to("A", target_is_directory=True)
            (root / "library").symlink_to("Versions/Current/library")
            (self.source / receipt).write_text(receipt)

    def publish(self, key=KEY):
        self.cache.publish(PACKAGE, key, self.source, PRODUCTS)

    def restore(self, key=KEY):
        return self.cache.restore(PACKAGE, key, self.destination, PRODUCTS)

    def test_restore_copies_declared_products_and_preserves_internal_links(self):
        (self.source / "unrelated.tar").touch()
        self.assertFalse(self.restore())
        self.publish()
        self.assertFalse(self.restore("b" * 64))
        self.assertTrue(self.restore())
        expected = {name for pair in PRODUCTS for name in pair}
        self.assertEqual({path.name for path in self.destination.iterdir()}, expected)
        self.assertEqual(
            os.readlink(self.destination / PRODUCTS[0][0] / "library"), "Versions/Current/library"
        )
        for path in (LIBRARY, Path(RECEIPT)):
            copies = [
                root / path for root in (self.source, self.slot / "Artifacts", self.destination)
            ]
            self.assertEqual(len({file.stat().st_ino for file in copies}), len(copies))
            original = copies[0].read_bytes()
            copies[-1].write_bytes(b"changed during verification")
            self.assertTrue(all(file.read_bytes() == original for file in copies[:-1]))

    def test_abandoned_or_invalid_copy_does_not_install_artifacts(self):
        substitutions = {
            "missing": lambda cache: (cache / PRODUCTS[-1][1]).unlink(),
            "linked receipt": lambda cache: (cache / "alias.build.json").symlink_to(
                self.source / RECEIPT
            ),
            "escaping framework link": lambda cache: (cache / PRODUCTS[0][0] / "escape").symlink_to(
                self.source / RECEIPT
            ),
        }
        for name, change in substitutions.items():
            with self.subTest(name=name):
                self.publish()
                cache = self.slot / "Artifacts"
                change(cache)
                if name == "linked receipt":
                    (cache / RECEIPT).unlink()
                    (cache / "alias.build.json").rename(cache / RECEIPT)
                self.assertFalse(self.restore())
                self.assertFalse(os.path.lexists(self.destination))

    def test_unsafe_cache_slot_is_left_intact(self):
        self.publish()
        old = self.root / "owned"
        self.slot.rename(old)
        self.slot.symlink_to(old, target_is_directory=True)
        self.assertFalse(self.restore())
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual((old / "Artifacts" / RECEIPT).read_text(), RECEIPT)

    def test_parent_path_alias_does_not_prevent_reuse(self):
        self.publish()
        parent_alias = self.root / "alias"
        parent_alias.symlink_to(self.root, target_is_directory=True)
        self.cache.directory = parent_alias / self.cache.directory.name
        self.assertTrue(self.restore())

    def test_publication_failure_keeps_the_previous_snapshot(self):
        self.publish()
        move = os.replace

        def fail_to_install(source, target):
            if Path(source).name == "snapshot":
                raise OSError("destination failure")
            move(source, target)

        with (
            patch("sdk_tooling.artifacts.os.replace", side_effect=fail_to_install),
            self.assertRaisesRegex(OSError, "destination failure"),
        ):
            self.publish("b" * 64)
        self.assertTrue(self.restore())

    def test_read_and_write_take_the_same_per_package_lock(self):
        self.publish()
        with artifacts.build_lock(self.cache.directory / f".{PACKAGE}-lock"):
            self.assertFalse(self.restore())
            with self.assertRaises(RuntimeError):
                self.publish()
            self.cache.publish("other-sdk", KEY, self.source, PRODUCTS)
        self.assertTrue(self.restore())

    def producer(self, destination):
        producer = Mock(root=destination.parent)
        producer.verify.side_effect = lambda **_: (destination / RECEIPT).read_text() == RECEIPT

        def build(*, available):
            self.assertFalse(available)
            self.assertFalse(destination.exists())
            shutil.copytree(self.source, destination, symlinks=True)

        producer.ensure.side_effect = build
        return producer

    def test_prepare_reuses_a_verified_cold_build_and_rejects_corruption(self):
        first = self.producer(self.destination)
        self.assertTrue(self.prepare(first))
        self.assertEqual(first.mock_calls, [call.ensure(available=False)])

        second_destination = self.root / "another-checkout" / "Artifacts"
        second_destination.parent.mkdir()
        second = self.producer(second_destination)
        self.assertTrue(self.prepare(second))
        self.assertEqual(second.mock_calls, [call.verify(check=False)])
        self.assertFalse(self.prepare(second))

        shutil.rmtree(second_destination)
        second.reset_mock()
        receipt = self.slot / "Artifacts" / RECEIPT
        receipt.write_text("changed after publication")
        self.assertTrue(self.prepare(second))
        self.assertEqual(
            second.mock_calls, [call.verify(check=False), call.ensure(available=False)]
        )
        self.assertEqual(receipt.read_text(), RECEIPT)

    def test_prepare_publishes_only_while_source_and_key_still_match(self):
        producer = self.producer(self.destination)
        self.assertFalse(self.prepare(producer, verify_source=lambda: False))
        self.assertEqual(producer.mock_calls, [])
        for verify, keys in (([True, False], [KEY]), ([True, True], [KEY, "b" * 64])):
            with self.subTest(verify=verify):
                self.cache.key.side_effect = keys
                self.assertTrue(self.prepare(producer, verify_source=Mock(side_effect=verify)))
                self.assertFalse(self.slot.exists())
                shutil.rmtree(self.destination)

    def test_cache_path_inside_the_producer_checkout_uses_the_usual_path(self):
        producer = self.producer(self.destination)
        self.cache.directory = self.destination / "cache"
        self.assertFalse(self.prepare(producer))
        self.assertFalse(self.destination.exists())
        self.cache.key.assert_not_called()

    def prepare(self, producer, *, verify_source=lambda: True):
        return self.cache.prepare(
            producer, PACKAGE, "1" * 40, PRODUCTS, verify_source=verify_source
        )
