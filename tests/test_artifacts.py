import errno
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sdk_tooling import artifacts
from sdk_tooling.artifacts import build_lock, hashes, publish, write_json
from tests.filesystem_fixtures import symlink_or_skip


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def file(self, relative, content=b"owned bytes"):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_hashes_record_file_bytes_and_symlink_targets(self):
        data = b"library bytes"
        library = self.file("library.bin", data)
        link = self.root / "link"
        missing_link = self.root / "missing-link"
        symlink_or_skip(self, link, library.name)
        symlink_or_skip(self, missing_link, "missing")

        self.assertEqual(
            hashes([library, link, missing_link], self.root),
            {
                "library.bin": hashlib.sha256(data).hexdigest(),
                "link": hashlib.sha256(b"symlink:library.bin").hexdigest(),
                "missing-link": hashlib.sha256(b"symlink:missing").hexdigest(),
            },
        )

    def test_native_staging_reads_framework_symlink_without_modifying_source(self):
        native = self.file("Native.framework/Versions/A/Native", b"accepted native")
        link = self.root / "Native.framework/Native"
        symlink_or_skip(self, link, native.relative_to(link.parent))
        before = native.read_bytes()
        destination = self.root / "runtime/native.dll"
        accepted = hashlib.sha256(before).hexdigest()
        with patch.object(artifacts, "file_sha256", wraps=artifacts.file_sha256) as digest:
            self.assertEqual(
                artifacts.stage_native(link, destination, expected_sha256=accepted), destination
            )
        self.assertEqual(sum(call.args == (native.resolve(),) for call in digest.call_args_list), 1)
        self.assertEqual(destination.read_bytes(), before)
        self.assertEqual(native.read_bytes(), before)
        self.assertTrue(link.is_symlink())
        self.assertEqual(list(destination.parent.iterdir()), [destination])

    def test_native_staging_rejects_same_file_and_destination_symlink(self):
        native = self.file("native.dll")
        link = self.root / "link.dll"
        symlink_or_skip(self, link, native)
        for destination in (native, link):
            with self.subTest(destination=destination), self.assertRaises(ValueError):
                artifacts.stage_native(native, destination)
        self.assertEqual(native.read_bytes(), b"owned bytes")

    def test_bad_native_copy_preserves_previous_staging_and_cleans_temporary(self):
        native = self.file("accepted.dll", b"new accepted")
        destination = self.file("runtime/native.dll", b"previous accepted")

        copy = artifacts.copy_sha256

        def corrupt(source, target):
            digest = copy(source, target)
            target.seek(0)
            target.write(b"bad copy")
            return digest

        with (
            patch.object(artifacts, "copy_sha256", side_effect=corrupt),
            self.assertRaises(ValueError),
        ):
            artifacts.stage_native(native, destination)
        self.assertEqual(destination.read_bytes(), b"previous accepted")
        self.assertEqual(native.read_bytes(), b"new accepted")
        self.assertEqual(list(destination.parent.iterdir()), [destination])

    def test_native_source_change_during_staging_is_rejected(self):
        native = self.file("accepted.dll", b"before")
        destination = self.root / "runtime/native.dll"
        copy = shutil.copyfile

        def changed(source, target):
            copy(source, target)
            native.write_bytes(b"changed during copy")

        copy_without_digest = artifacts.copy_sha256

        def changed_stream(source, target):
            digest = copy_without_digest(source, target)
            native.write_bytes(b"changed during copy")
            return digest

        for expected in (None, hashlib.sha256(b"before").hexdigest()):
            native.write_bytes(b"before")
            copier, replacement = (
                (artifacts, changed_stream) if expected is None else (artifacts.shutil, changed)
            )
            method = "copy_sha256" if expected is None else "copyfile"
            with (
                self.subTest(expected=expected),
                patch.object(copier, method, side_effect=replacement),
                self.assertRaises(ValueError),
            ):
                artifacts.stage_native(native, destination, expected_sha256=expected)
            self.assertFalse(destination.exists())

    def test_failed_verification_restores_every_previous_artifact(self):
        stage = self.root / "stage"
        destination = self.root / "Artifacts"
        stage.mkdir()
        destination.mkdir()
        (stage / "new").write_bytes(b"new")
        (destination / "original").write_bytes(b"previous")
        before = hashes(destination.rglob("*"), self.root)
        with self.assertRaisesRegex(RuntimeError, "verification"):
            publish(stage, destination, lambda: (_ for _ in ()).throw(RuntimeError("verification")))
        self.assertEqual(hashes(destination.rglob("*"), self.root), before)
        self.assertEqual((self.root / "rejected-artifacts/new").read_bytes(), b"new")

    def test_install_failure_restores_previous_tree(self):
        stage, destination = self.root / "stage", self.root / "Artifacts"
        stage.mkdir()
        destination.mkdir()
        (destination / "original").write_text("original")
        normal = os.replace

        def replace(source, target):
            if source == stage:
                raise OSError("disk failure")
            normal(source, target)

        with (
            patch("sdk_tooling.artifacts.os.replace", side_effect=replace),
            self.assertRaises(OSError),
        ):
            publish(stage, destination, lambda: None)
        self.assertEqual((destination / "original").read_text(), "original")

    def test_interrupt_during_backup_move_restores_previous_tree(self):
        stage, destination = self.root / "stage", self.root / "Artifacts"
        stage.mkdir()
        destination.mkdir()
        (destination / "original").write_bytes(b"previous")
        normal = os.replace

        def replace(source, target):
            normal(source, target)
            if source == destination:
                raise KeyboardInterrupt()

        with (
            patch("sdk_tooling.artifacts.os.replace", side_effect=replace),
            self.assertRaises(KeyboardInterrupt),
        ):
            publish(stage, destination, lambda: self.fail("Interrupted stage was verified"))
        self.assertEqual((destination / "original").read_bytes(), b"previous")
        self.assertEqual(list(self.root.glob(".Artifacts.rollback-*")), [])

    def test_failed_rollback_retains_previous_tree_after_staging_cleanup(self):
        destination = self.root / "Artifacts"
        destination.mkdir()
        (destination / "original").write_bytes(b"last valid artifact")
        normal = os.replace
        with tempfile.TemporaryDirectory(dir=self.root) as temporary:
            stage = Path(temporary) / "stage"
            stage.mkdir()
            (stage / "new").write_bytes(b"rejected artifact")

            def replace(source, target):
                if source.name == "previous-artifacts" and target == destination:
                    raise PermissionError("rollback rename blocked")
                normal(source, target)

            def verify():
                raise ValueError("invalid staged artifact")

            with (
                patch("sdk_tooling.artifacts.os.replace", side_effect=replace),
                self.assertRaises(PermissionError) as failure,
            ):
                publish(stage, destination, verify)

        candidates = list(self.root.glob(".Artifacts.rollback-*/previous-artifacts"))
        self.assertEqual(len(candidates), 1)
        self.assertEqual((candidates[0] / "original").read_bytes(), b"last valid artifact")
        self.assertIn(str(candidates[0]), "\n".join(failure.exception.__notes__))
        self.assertIsInstance(failure.exception.__context__, ValueError)
        self.assertFalse(destination.exists())

    def test_failed_first_publication_restores_absence(self):
        stage, destination = self.root / "stage", self.root / "Artifacts"
        stage.mkdir()
        with self.assertRaises(KeyboardInterrupt):
            publish(stage, destination, lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
        self.assertFalse(destination.exists())

    def test_success_installs_complete_stage(self):
        stage, destination = self.root / "stage", self.root / "Artifacts"
        stage.mkdir()
        (stage / "receipt").write_text("complete")
        publish(
            stage,
            destination,
            lambda: self.assertEqual((destination / "receipt").read_text(), "complete"),
        )
        self.assertFalse(stage.exists())

    def test_framework_publication_keeps_siblings_and_rolls_back_the_selected_pair(self):
        destination = self.root / "Artifacts"
        bundle, receipt = "CSelected.xcframework", "selected.json"
        old_bundle = self.file(f"Artifacts/{bundle}/Native", b"previous native")
        old_receipt = self.file(f"Artifacts/{receipt}", b"previous receipt")
        sibling = self.file("Artifacts/COther.xcframework/Native", b"independent native")
        sibling_inode = sibling.stat().st_ino
        for reject in (True, False):
            with self.subTest(reject=reject):
                new_bundle = self.file(f"stage/{bundle}/Native", b"new native")
                new_receipt = self.file(f"stage/{receipt}", b"new receipt")

                def verify():
                    self.assertEqual(old_bundle.read_bytes(), b"new native")
                    self.assertEqual(old_receipt.read_bytes(), b"new receipt")
                    if reject:
                        raise ValueError("invalid selected product")

                if reject:
                    with self.assertRaisesRegex(ValueError, "invalid selected product"):
                        artifacts.publish_framework(
                            new_bundle.parent, new_receipt, destination, verify
                        )
                    self.assertEqual(old_bundle.read_bytes(), b"previous native")
                    self.assertEqual(old_receipt.read_bytes(), b"previous receipt")
                else:
                    artifacts.publish_framework(new_bundle.parent, new_receipt, destination, verify)
                    self.assertEqual(old_bundle.read_bytes(), b"new native")
                    self.assertEqual(old_receipt.read_bytes(), b"new receipt")
                self.assertEqual(sibling.stat().st_ino, sibling_inode)
                self.assertEqual(sibling.read_bytes(), b"independent native")
                self.assertEqual(list(destination.glob(".*.rollback-*")), [])

    def test_framework_publication_recovers_both_previous_members_if_rollback_is_blocked(self):
        destination = self.root / "Artifacts"
        bundle, receipt = "CSelected.xcframework", "selected.json"
        self.file(f"Artifacts/{bundle}/Native", b"previous native")
        self.file(f"Artifacts/{receipt}", b"previous receipt")
        new_bundle = self.file(f"stage/{bundle}/Native", b"new native")
        new_receipt = self.file(f"stage/{receipt}", b"new receipt")
        replace = os.replace

        def deny_rollback(source, target):
            if target == destination / bundle and ".rollback-" in source.parent.name:
                raise PermissionError("bundle restore blocked")
            replace(source, target)

        def reject():
            raise ValueError("invalid selected product")

        with (
            patch("sdk_tooling.artifacts.os.replace", side_effect=deny_rollback),
            self.assertRaises(PermissionError) as failure,
        ):
            artifacts.publish_framework(new_bundle.parent, new_receipt, destination, reject)
        (recovery,) = destination.glob(".*.rollback-*")
        self.assertIn(str(recovery), "\n".join(failure.exception.__notes__))
        self.assertEqual((recovery / bundle / "Native").read_bytes(), b"previous native")
        self.assertEqual((recovery / receipt).read_bytes(), b"previous receipt")

    def test_atomic_json_never_exposes_a_partial_record(self):
        destination = self.root / "receipt.json"
        destination.write_text('{"previous": true}')
        normal = json.dump

        def dumping(value, stream, **options):
            stream.write("{")
            stream.flush()
            self.assertEqual(json.loads(destination.read_text()), {"previous": True})
            stream.seek(0)
            normal(value, stream, **options)

        with patch("sdk_tooling.artifacts.json.dump", side_effect=dumping):
            write_json(destination, {"complete": True})
        self.assertEqual(json.loads(destination.read_text()), {"complete": True})

    def test_json_write_preserves_another_publishers_pending_file(self):
        destination = self.root / "receipt.json"
        pending = self.root / "receipt.json.pending"
        pending.write_text("another publisher")
        with self.assertRaises(FileExistsError):
            write_json(destination, {"complete": True})
        self.assertEqual(pending.read_text(), "another publisher")

    def test_build_lock_preserves_filesystem_errors(self):
        lock_function = "msvcrt.locking" if os.name == "nt" else "fcntl.flock"
        failure = OSError(errno.EIO, "fixture I/O failure")
        with patch(lock_function, side_effect=failure) as lock:
            with self.assertRaises(OSError) as caught:
                with build_lock(self.root / "build"):
                    self.fail("Publication started after the lock failed")
        self.assertIs(caught.exception, failure)
        lock.assert_called_once()

    def test_build_lock_excludes_another_publisher_and_releases_after_failure(self):
        directory = self.root / "build"
        with self.assertRaisesRegex(RuntimeError, "fixture"):
            with build_lock(directory):
                with self.assertRaisesRegex(RuntimeError, "owns this SDK"):
                    with build_lock(directory):
                        self.fail("A second publisher acquired the same SDK")
                raise RuntimeError("fixture")
        with build_lock(directory):
            with build_lock(self.root / "another-sdk"):
                pass


if __name__ == "__main__":
    unittest.main()
