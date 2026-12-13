import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sdk_tooling import artifacts, windows_delivery


class WindowsDeliveryTests(unittest.TestCase):
    def test_native_staging_keeps_previous_library_if_source_differs_from_receipt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            built, candidate = root / "built", root / "consumer"
            built.mkdir()
            candidate.mkdir()
            library = built / "fixture.dll"
            imports = built / "fixture.dll.lib"
            library.write_bytes(b"accepted library")
            imports.write_bytes(b"accepted import library")
            receipt = {"outputs": artifacts.hashes([library, imports], built)}
            previous = candidate / library.name
            previous.write_bytes(b"previous library")
            library.write_bytes(b"changed after verification")

            with self.assertRaisesRegex(ValueError, "staging changed the accepted artifact bytes"):
                windows_delivery.stage_verified_library(
                    SimpleNamespace(library="fixture"), built, candidate, receipt
                )

            self.assertEqual(previous.read_bytes(), b"previous library")
            self.assertEqual(list(candidate.iterdir()), [previous])

    def test_native_export_publishes_the_original_receipt_and_entire_inventory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            built, output, inventory = native_export_fixture(root)
            destination = output / "sdk-windows" / windows_delivery.RID
            (built / "native-build.json").write_bytes(b"changed receipt")
            with self.assertRaisesRegex(ValueError, "differ from the accepted build"):
                windows_delivery.export_native(built, inventory, output)
            self.assertEqual(list(destination.parent.iterdir()), [])

            (built / "native-build.json").write_bytes(b'{"schema":2}\r\n')
            windows_delivery.export_native(built, inventory, output)
            self.assertEqual(artifacts.hashes(artifacts.files(destination), destination), inventory)
            self.assertEqual((destination / "native-build.json").read_bytes(), b'{"schema":2}\r\n')

    def test_native_export_does_not_replace_an_output_created_during_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            built, output, inventory = native_export_fixture(root)
            destination = output / "sdk-windows" / windows_delivery.RID
            hashes = artifacts.hashes

            def occupy_during_verification(paths, stage):
                destination.mkdir()
                return hashes(paths, stage)

            with (
                patch.object(artifacts, "hashes", side_effect=occupy_during_verification),
                self.assertRaisesRegex(ValueError, "requires a new directory"),
            ):
                windows_delivery.export_native(built, inventory, output)
            self.assertEqual(list(destination.parent.iterdir()), [destination])
            self.assertEqual(list(destination.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "creating symlinks on Windows can require privileges")
    def test_native_export_rejects_parent_escape_and_dangling_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            built, output, inventory = native_export_fixture(root)
            output.mkdir()
            parent = output / "sdk-windows"
            outside = root / "other directory"
            parent.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "requires a new directory"):
                windows_delivery.export_native(built, inventory, output)
            self.assertFalse(outside.exists())
            parent.unlink()
            parent.mkdir()
            destination = parent / windows_delivery.RID
            destination.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "requires a new directory"):
                windows_delivery.export_native(built, inventory, output)
            self.assertTrue(destination.is_symlink())
            self.assertFalse(outside.exists())

    def test_locked_fetch_covers_build_and_notice_graphs(self):
        targets = (
            "x86_64-pc-windows-msvc",
            "aarch64-apple-darwin",
            "x86_64-apple-darwin",
        )
        args = windows_delivery.locked_fetch_args()
        self.assertEqual(args[:3], ("cargo", "fetch", "--locked"))
        self.assertEqual(args[3::2], ("--target",) * len(targets))
        self.assertEqual(args[4::2], targets)
        self.assertEqual(
            windows_delivery.locked_fetch_args(notice_targets=(windows_delivery.TARGET,)),
            ("cargo", "fetch", "--locked", "--target", windows_delivery.TARGET),
        )

    def test_captured_source_requires_commit_and_fingerprint(self):
        commit, digest = "a" * 40, "b" * 64
        values = {"VM_RUNNER_SOURCE_COMMIT": commit, "VM_RUNNER_SOURCE_FINGERPRINT": digest}
        with patch.dict(os.environ, values, clear=True):
            self.assertEqual(windows_delivery.acceptance_source(Path.cwd()), (commit, digest))
            del os.environ["VM_RUNNER_SOURCE_FINGERPRINT"]
            with self.assertRaisesRegex(ValueError, "workspace SHA-256"):
                windows_delivery.acceptance_source(Path.cwd())

    def test_uncommitted_checkout_cannot_supply_acceptance_source(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(
                subprocess,
                "check_output",
                return_value=b"# branch.oid " + b"a" * 40 + b"\0? raw-name-\xff\0",
            ),
            self.assertRaisesRegex(ValueError, "clean committed checkout"),
        ):
            windows_delivery.acceptance_source(Path.cwd())

    def test_committed_checkout_uses_the_full_git_hash_from_status(self):
        for commit in ("a" * 40, "b" * 64):
            output = f"# branch.oid {commit}\0# branch.head (detached)\0".encode()
            with (
                self.subTest(commit=commit),
                patch.object(subprocess, "check_output", return_value=output) as git,
            ):
                source = windows_delivery.acceptance_source(
                    Path.cwd(), match_actions=True, environment={"GITHUB_SHA": commit}
                )
                self.assertEqual(source, (commit, None))
                git.assert_called_once()


def native_export_fixture(root):
    built = root / "built"
    (built / "Other").mkdir(parents=True)
    (built / "lib.dll").write_bytes(b"native fixture")
    (built / "Other" / "notice.txt").write_bytes(b"license fixture")
    (built / "native-build.json").write_bytes(b'{"schema":2}\r\n')
    return built, root / "accepted outputs", artifacts.hashes(artifacts.files(built), built)
