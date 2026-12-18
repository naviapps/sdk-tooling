import hashlib
import json
import os
import stat
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile

from sdk_tooling import c_headers
from sdk_tooling.artifacts import files, hashes
from sdk_tooling.macos_framework import framework_inventory
from sdk_tooling.xcframework_archive import _write_archive, archive_xcframeworks
from tests.git_fixtures import fixture_git


@unittest.skipIf(os.name == "nt", "XCFramework archive fixtures require Unix symlinks")
class XcframeworkArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.sdk = self.workspace / "sdk"
        self.sdk.mkdir()
        fixture_git(self.sdk, "init", "--quiet")
        (self.sdk / ".gitignore").write_text(
            "/.native-build/native.lock\n"
            "/Artifacts/CFixture.xcframework/\n/Artifacts/native-build.json\n"
            "/Artifacts/CSecond.xcframework/\n/Artifacts/second-native-build.json\n",
            encoding="utf-8",
        )
        self.source = self.sdk / "Cargo.toml"
        self.source.write_text("[workspace]\n", encoding="utf-8")
        self.artifact = self.sdk / "Artifacts/CFixture.xcframework"
        self.library = self.artifact / "CFixture.framework/Versions/A/CFixture"
        self.library.parent.mkdir(parents=True)
        self.library.write_bytes(b"generated framework binary")
        self.library.chmod(0o755)
        self.alias = self.library.parent.parent.parent / "CFixture"
        self.alias.symlink_to("Versions/A/CFixture")
        self.receipt = self.artifact.parent / "native-build.json"
        self.record()
        fixture_git(self.sdk, "add", "--all")
        fixture_git(self.sdk, "commit", "--quiet", "-m", "Fixture")
        self.revision = fixture_git(self.sdk, "rev-parse", "HEAD")
        self.product = SimpleNamespace(
            root=self.sdk,
            module="CFixture",
            artifact=self.artifact,
            receipt=self.receipt,
            _verify_receipt=Mock(side_effect=self.verify_archive_receipt),
        )
        self.inspect = Mock()
        self.open_inspector = self.enterContext(
            patch(
                "sdk_tooling.xcframework_archive.framework_inspector",
                return_value=nullcontext(self.inspect),
            )
        )
        self.select_products = self.enterContext(
            patch(
                "sdk_tooling.xcframework_archive.xcframeworks",
                return_value={"fixture": self.product},
            )
        )

    def record(self):
        self.receipt.write_text(
            json.dumps({"outputs": hashes(files(self.artifact), self.sdk)}), encoding="utf-8"
        )

    @staticmethod
    def verify_archive_receipt(record, *, capture_outputs, **_):
        if capture_outputs() != record["outputs"]:
            raise ValueError("Native artifact differs from its receipt")

    def add_second_product(self):
        artifact = self.artifact.with_name("CSecond.xcframework")
        receipt = self.receipt.with_name("second-native-build.json")
        artifact.mkdir()
        (artifact / "CSecond").write_bytes(b"second framework binary")
        receipt.write_text(
            json.dumps({"outputs": hashes(files(artifact), self.sdk)}), encoding="utf-8"
        )
        second = SimpleNamespace(
            root=self.sdk,
            module="CSecond",
            artifact=artifact,
            receipt=receipt,
            _verify_receipt=Mock(side_effect=self.verify_archive_receipt),
        )
        self.select_products.return_value["second"] = second
        return second

    def test_framework_inventory_matches_existing_digests_from_both_receipt_roots(self):
        self.assertEqual(
            framework_inventory(self.artifact, relative_to=self.sdk),
            json.loads(self.receipt.read_bytes())["outputs"],
        )
        self.assertEqual(
            framework_inventory(self.artifact, relative_to=self.artifact),
            {
                "CFixture.framework/CFixture": hashlib.sha256(
                    b"symlink:Versions/A/CFixture"
                ).hexdigest(),
                "CFixture.framework/Versions/A/CFixture": hashlib.sha256(
                    self.library.read_bytes()
                ).hexdigest(),
            },
        )

    def test_framework_inventory_rejects_invalid_paths_and_unresolved_links(self):
        invalid = self.artifact / "invalid."
        invalid.mkdir()
        with self.assertRaisesRegex(ValueError, "Invalid or aliased framework input"):
            framework_inventory(self.artifact, relative_to=self.sdk)
        invalid.rmdir()
        self.alias.unlink()
        self.alias.symlink_to("Missing")
        with self.assertRaisesRegex(ValueError, "Cannot resolve framework link"):
            framework_inventory(self.artifact, relative_to=self.sdk)
        self.alias.unlink()
        self.alias.symlink_to(self.alias.name)
        with self.assertRaisesRegex(ValueError, "Cannot resolve framework link"):
            framework_inventory(self.artifact, relative_to=self.sdk)

    def test_archives_ignore_timestamps_and_preserve_links_and_modes(self):
        fixture_git(self.sdk, "checkout", "--quiet", "--detach", self.revision)
        with (self.sdk / ".git/info/exclude").open("a", encoding="utf-8") as exclude:
            exclude.write("\n/target/\n")
        self.library.write_bytes(b"regenerated framework binary")
        nested_link = self.alias.with_name("Réseau")
        nested_link.symlink_to("Versions/../Versions/A/CFixture")
        self.record()
        receipt_bytes = (
            json.dumps(json.loads(self.receipt.read_bytes()), ensure_ascii=False) + "\n"
        ).encode()
        self.receipt.write_bytes(receipt_bytes)
        first = archive_xcframeworks(self.sdk, self.workspace / "first", revision=self.revision)
        os.utime(self.library, (1, 1))
        second = archive_xcframeworks(self.sdk, self.workspace / "second")
        self.assertTrue((self.sdk / "target/sdk-tooling").is_dir())
        self.assertEqual(first.read_bytes(), second.read_bytes())
        record = json.loads(first.read_bytes())
        self.assertEqual((record["schema"], record["revision"]), (1, self.revision))
        module = record["artifacts"]["CFixture"]
        for output in (module, module["receipt"]):
            payload = (first.parent / output["file"]).read_bytes()
            self.assertEqual(output["bytes"], len(payload))
            self.assertEqual(output["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual((first.parent / module["receipt"]["file"]).read_bytes(), receipt_bytes)
        archive_path = first.parent / module["file"]
        self.assertEqual(archive_path.read_bytes(), (second.parent / module["file"]).read_bytes())
        with ZipFile(archive_path) as archive:
            self.assertIsNone(archive.testzip())
            link = archive.getinfo(self.alias.relative_to(self.artifact.parent).as_posix())
            executable = archive.getinfo(self.library.relative_to(self.artifact.parent).as_posix())
            self.assertEqual(archive.namelist()[0], "CFixture.xcframework/")
            root = archive.getinfo("CFixture.xcframework/")
            self.assertTrue(stat.S_ISDIR(root.external_attr >> 16))
            self.assertTrue(root.external_attr & 0x10)
            self.assertEqual(root.date_time, (1980, 1, 1, 0, 0, 0))
            self.assertTrue(stat.S_ISLNK(link.external_attr >> 16))
            self.assertEqual(archive.read(link), b"Versions/A/CFixture")
            self.assertEqual(
                archive.read(nested_link.relative_to(self.artifact.parent).as_posix()),
                b"Versions/../Versions/A/CFixture",
            )
            self.assertEqual(stat.S_IMODE(executable.external_attr >> 16), 0o755)
            self.assertEqual(archive.read(executable), self.library.read_bytes())
        self.assertEqual(self.product._verify_receipt.call_count, 2)
        for call in self.product._verify_receipt.call_args_list:
            self.assertEqual(call.args, (json.loads(self.receipt.read_bytes()),))
            self.assertIs(call.kwargs["inspector"], self.inspect)

    def test_validates_all_archived_products_with_one_inspector_session(self):
        second = self.add_second_product()

        index = archive_xcframeworks(self.sdk, self.workspace / "archive")

        self.assertFalse((self.sdk / "target").exists())
        self.assertEqual(set(json.loads(index.read_bytes())["artifacts"]), {"CFixture", "CSecond"})
        self.open_inspector.assert_called_once()
        first_call = self.product._verify_receipt.call_args
        second_call = second._verify_receipt.call_args
        self.assertEqual(second._verify_receipt.call_count, 1)
        self.assertEqual(second_call.args, (json.loads(second.receipt.read_bytes()),))
        self.assertIs(first_call.kwargs["inspector"], self.inspect)
        self.assertIs(second_call.kwargs["inspector"], self.inspect)
        self.assertTrue(callable(first_call.kwargs["receipt_session"]))
        self.assertIs(second_call.kwargs["receipt_session"], first_call.kwargs["receipt_session"])
        self.assertIsNot(
            second_call.kwargs["capture_outputs"], first_call.kwargs["capture_outputs"]
        )

    def test_rejects_an_earlier_product_changed_during_later_native_verification(self):
        second = self.add_second_product()
        destination = self.workspace / "archive"
        for path, changed in (
            (self.library, b"drift"),
            (self.receipt, self.receipt.read_bytes() + b"\n"),
        ):
            with self.subTest(path=path.name):
                original = path.read_bytes()

                def change_earlier_product(record, *, capture_outputs, **kwargs):
                    self.verify_archive_receipt(record, capture_outputs=capture_outputs, **kwargs)
                    path.write_bytes(changed)

                second._verify_receipt.side_effect = change_earlier_product
                with self.assertRaisesRegex(ValueError, "changed during archive: CFixture"):
                    archive_xcframeworks(self.sdk, destination)
                self.assertFalse(destination.exists())
                path.write_bytes(original)

    def test_rejects_source_edits_and_unowned_artifacts(self):
        destination = self.workspace / "archive"
        self.source.write_text("dirty source", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "must be clean"):
            archive_xcframeworks(self.sdk, destination)
        fixture_git(self.sdk, "restore", self.source)
        (self.artifact.parent / "unowned\n# branch.oid fake.zip").write_bytes(
            b"private SDK metadata"
        )
        with self.assertRaisesRegex(ValueError, "must be clean"):
            archive_xcframeworks(self.sdk, destination)
        self.product._verify_receipt.assert_not_called()
        self.assertFalse(destination.exists())

    def test_rejects_a_modified_tracked_framework_before_preparing_headers(self):
        fixture_git(self.sdk, "add", "--force", "--", self.library)
        fixture_git(self.sdk, "commit", "--quiet", "-m", "Track the framework binary")
        self.library.write_bytes(b"edited tracked framework")
        destination = self.workspace / "archive"
        with (
            patch("sdk_tooling.xcframework_archive.prepare_generated") as headers,
            self.assertRaisesRegex(ValueError, "must be clean"),
        ):
            archive_xcframeworks(self.sdk, destination)
        headers.assert_not_called()
        self.select_products.assert_not_called()
        self.assertFalse(destination.exists())

    def test_verifies_generated_headers_only_after_the_clean_source_check(self):
        self.source.write_text("dirty source", encoding="utf-8")
        destination = self.workspace / "archive"
        with (
            patch("sdk_tooling.xcframework_archive.prepare_generated") as headers,
            self.assertRaisesRegex(ValueError, "must be clean"),
        ):
            archive_xcframeworks(self.sdk, destination)
        headers.assert_not_called()
        fixture_git(self.sdk, "restore", self.source)
        with (
            patch("sdk_tooling.xcframework_archive.prepare_generated") as headers,
            self.assertRaisesRegex(ValueError, "headers differ"),
        ):
            headers.side_effect = ValueError("headers differ")
            archive_xcframeworks(self.sdk, destination)
        headers.assert_called_once_with(self.sdk, verify=True)
        self.select_products.assert_not_called()
        self.product._verify_receipt.assert_not_called()
        self.assertFalse(destination.exists())

    def test_matching_receipt_cannot_admit_a_stale_generated_header(self):
        manifest = self.sdk / "sdk-tooling.toml"
        manifest.write_text(
            '[[native.artifacts]]\nid = "fixture"\nsymbol_prefix = "fixture_"\n',
            encoding="utf-8",
        )
        ffi = self.sdk / "crates/ffi"
        (ffi / "src").mkdir(parents=True)
        (ffi / "src/lib.rs").touch()
        (ffi / "cbindgen.toml").touch()
        (ffi / "Cargo.toml").write_text(
            '[package]\nname = "fixture"\n'
            '[package.metadata.c-bindings]\nmodule = "CFixture"\ngenerated = true\n',
            encoding="utf-8",
        )
        with (self.sdk / ".gitignore").open("a", encoding="utf-8") as ignore:
            ignore.write("/crates/ffi/include/fixture.h\n/crates/ffi/module.modulemap\n")
        fixture_git(self.sdk, "add", "--all")
        fixture_git(self.sdk, "commit", "--quiet", "-m", "Declare generated C headers")

        retained = self.artifact / "macos-arm64_x86_64/CFixture.framework/Versions/A"
        header = retained / "Headers/fixture.h"
        module_map = retained / "Modules/module.modulemap"
        header.parent.mkdir(parents=True)
        module_map.parent.mkdir()
        module_map.write_bytes(
            b'framework module CFixture {\n  umbrella header "fixture.h"\n  export *\n}\n'
        )
        fresh_header = b"void fixture_current(void);\n"
        header.write_bytes(b"void fixture_stale(void);\n")
        self.record()
        destination = self.workspace / "archive"

        with (
            patch.object(
                c_headers,
                "_run_generator",
                side_effect=[ValueError("Generated C headers or module maps differ"), None],
            ) as declarations,
        ):
            with self.assertRaisesRegex(ValueError, "Generated C headers or module maps differ"):
                archive_xcframeworks(self.sdk, destination)
            self.product._verify_receipt.assert_not_called()
            self.assertFalse(destination.exists())
            self.assertFalse((ffi / "include/fixture.h").exists())
            declarations.assert_called_once()
            self.assertIs(declarations.call_args.kwargs["verify"], True)

            header.write_bytes(fresh_header)
            self.record()
            index = archive_xcframeworks(self.sdk, destination)
        self.assertEqual(declarations.call_count, 2)
        self.assertIs(declarations.call_args.kwargs["verify"], True)
        self.assertTrue(index.is_file())
        with ZipFile(destination / "CFixture.xcframework.zip") as archive:
            self.assertEqual(
                archive.read(header.relative_to(self.artifact.parent).as_posix()), fresh_header
            )

    def test_rejects_an_escaping_symlink(self):
        destination = self.workspace / "archive"
        self.alias.unlink()
        self.alias.symlink_to(self.source)
        self.record()
        with self.assertRaisesRegex(ValueError, "link escapes"):
            archive_xcframeworks(self.sdk, destination)
        self.assertFalse(destination.exists())

    def test_rejects_framework_bytes_that_differ_from_the_receipt(self):
        destination = self.workspace / "archive"
        self.library.write_bytes(b"drift")
        with self.assertRaisesRegex(ValueError, "Native artifact differs from its receipt"):
            archive_xcframeworks(self.sdk, destination)
        self.assertFalse(destination.exists())

    def test_rejects_framework_root_permission_drift_during_capture(self):
        destination = self.workspace / "archive"
        self.artifact.chmod(0o755)

        def change_root_permissions(product, receipt, placement, stage):
            evidence = _write_archive(product, receipt, placement, stage)
            self.artifact.chmod(0o700)
            return evidence

        with (
            patch(
                "sdk_tooling.xcframework_archive._write_archive",
                side_effect=change_root_permissions,
            ),
            self.assertRaisesRegex(ValueError, "changed during archive: CFixture"),
        ):
            archive_xcframeworks(self.sdk, destination)
        self.assertFalse(destination.exists())
