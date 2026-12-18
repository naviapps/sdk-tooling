"""Verify the standalone Cargo source helper with a real local checkout."""

import os
import shutil
import tempfile
import unittest
import zlib
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from sdk_tooling.git_sources import (
    git_notice_files,
    git_notice_files_batch,
    pinned_checkout_root,
    verify_checkout,
    verify_checkouts,
    verify_inherited_notice_tree,
)
from sdk_tooling.registry_sources import inspection_runner
from tests.git_fixtures import fixture_git


class GitSourceTests(unittest.TestCase):
    def test_checkout_identity_requires_a_root_and_the_exact_revision(self):
        revision = "a" * 40
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary).resolve()
            self.assertEqual(
                pinned_checkout_root(f"{repository}\r\n{revision}\r\n".encode(), revision),
                repository,
            )
            for identity in (f"\n{revision}\n", f"{repository}\n{'b' * 40}\n", revision):
                with self.subTest(identity=identity):
                    self.assertIsNone(pinned_checkout_root(identity.encode(), revision))

    def test_nested_crate_and_explicit_notice_are_bound_to_the_git_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary).resolve()
            crate = repository / "crates" / "fixture"
            crate.mkdir(parents=True)
            (crate / "Cargo.toml").write_bytes(b"[package]\nname = 'fixture'\n")
            notice = repository / "ThirdParty" / "LICENSE"
            notice.parent.mkdir()
            notice.write_bytes(b"Pinned license bytes\n")
            fixture_git(repository, "init", "--quiet", "--object-format=sha1")
            fixture_git(repository, "add", ".")
            fixture_git(repository, "commit", "--quiet", "-m", "Fixture")
            revision = fixture_git(repository, "rev-parse", "HEAD")
            (repository / ".cargo-ok").write_bytes(b"Cargo marker\n")
            env = dict(os.environ, GIT_DIR="unused-fixture-dir", GIT_CONFIG_COUNT="unused")

            def verify(path, **options):
                return verify_checkout(
                    path,
                    revision,
                    inspection_runner(path, env),
                    extra_paths=lambda _: ("ThirdParty/LICENSE", ".cargo/config.toml"),
                    **options,
                )

            expected = (
                repository,
                {
                    "ThirdParty/LICENSE": b"Pinned license bytes\n",
                    "crates/fixture/Cargo.toml": b"[package]\nname = 'fixture'\n",
                },
            )
            self.assertEqual(verify(crate, omit={"ThirdParty"}), expected)
            self.assertEqual(verify(repository), expected)
            fixture_git(repository, "update-index", "--assume-unchanged", "ThirdParty/LICENSE")
            notice.write_bytes(b"Edited license bytes\n")
            self.assertEqual(fixture_git(repository, "status", "--porcelain=v1"), "?? .cargo-ok")
            with self.assertRaisesRegex(ValueError, "bytes differ from the pinned commit"):
                verify(crate)

    def test_notices_select_only_the_pinned_package_and_its_containing_workspace(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary).resolve()
            workspace = repository / "workspace"
            crate = workspace / "crates" / "fixture"
            originals = {
                "LICENSE": b"outer license\n",
                "workspace/Cargo.toml": b'[workspace]\nmembers = ["crates/fixture"]\n',
                "workspace/LICENSE": b"Workspace license\r\n",
                "workspace/crates/fixture/Cargo.toml": b"[package]\nname = 'fixture'\n",
                "workspace/crates/fixture/NOTICE": b"Package notice\n",
                "workspace/crates/fixture/vendor/COPYRIGHT": b"Bundled notice\r\n",
                "workspace/crates/sibling/NOTICE": b"Unrelated package notice\n",
                "workspace/legal/project.txt": b"Explicit upstream license\n",
            }
            for relative, data in originals.items():
                path = repository / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            fixture_git(repository, "init", "--quiet", "--object-format=sha1")
            fixture_git(repository, "add", ".")
            fixture_git(repository, "commit", "--quiet", "-m", "Fixture")
            revision = fixture_git(repository, "rev-parse", "HEAD")
            git = inspection_runner(crate, os.environ)

            self.assertEqual(
                git_notice_files(crate, revision, "../../legal/project.txt", git=git),
                {
                    "LICENSE": originals["workspace/LICENSE"],
                    "crates/fixture/NOTICE": originals["workspace/crates/fixture/NOTICE"],
                    "crates/fixture/vendor/COPYRIGHT": originals[
                        "workspace/crates/fixture/vendor/COPYRIGHT"
                    ],
                    "legal/project.txt": originals["workspace/legal/project.txt"],
                },
            )
            with self.assertRaisesRegex(ValueError, "license-file is missing"):
                git_notice_files(crate, revision, "../../legal/missing.txt", git=git)
            with self.assertRaisesRegex(ValueError, "Unsafe upstream notice"):
                git_notice_files(crate, revision, "../../../LICENSE", git=git)

            fixture_git(
                repository, "update-index", "--assume-unchanged", "workspace/legal/project.txt"
            )
            (workspace / "legal/project.txt").write_bytes(b"Edited explicit license\n")
            self.assertEqual(fixture_git(repository, "status", "--porcelain=v1"), "")
            with self.assertRaisesRegex(ValueError, "bytes differ from the pinned commit"):
                git_notice_files(crate, revision, "../../legal/project.txt", git=git)


class BatchedCheckoutTests(unittest.TestCase):
    originals = {
        ".gitignore": b"generated/\n",
        "Cargo.toml": b"[workspace]\n",
        "README.md": b"Unselected file\n",
        "crates/first/src/lib.rs": b"First crate\n",
        "crates/second/src/lib.rs": b"Second crate\n",
        "legal/LICENSE": b"Shared license\r\n",
        "legal/NOTICE": b"First crate notice\r\n",
    }

    def setUp(self):
        self.repository = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name, data in self.originals.items():
            path = self.repository / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        fixture_git(self.repository, "init", "--quiet", "--object-format=sha1")
        fixture_git(self.repository, "add", ".")
        fixture_git(self.repository, "commit", "--quiet", "-m", "Fixture")
        self.revision = fixture_git(self.repository, "rev-parse", "HEAD")
        (self.repository / ".cargo-ok").write_bytes(b"Cargo marker\n")
        self.requests = [
            (
                self.repository / "crates/first",
                self.revision,
                ("Cargo.toml", "legal/LICENSE", "legal/NOTICE", ".cargo/config.toml"),
            ),
            (self.repository / "crates/second", self.revision, ("Cargo.toml", "legal/LICENSE")),
        ]
        self.commands = []

    def git(self, cwd, operation, *arguments):
        self.commands.append((cwd, arguments))
        return inspection_runner(cwd, os.environ)(operation, *arguments)

    def commit_files(self, files):
        for name, data in files.items():
            path = self.repository / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        fixture_git(self.repository, "add", "--", *files)
        fixture_git(self.repository, "commit", "--quiet", "-m", "Notices")
        return fixture_git(self.repository, "rev-parse", "HEAD")

    def test_reads_the_union_once_and_returns_only_each_crates_selection(self):
        reads = Counter()
        read_bytes = Path.read_bytes

        def read(path):
            reads[path.relative_to(self.repository).as_posix()] += 1
            return read_bytes(path)

        with patch.object(Path, "read_bytes", read):
            verified = verify_checkouts(self.requests, self.git)
        first_paths = {
            "Cargo.toml",
            "crates/first/src/lib.rs",
            "legal/LICENSE",
            "legal/NOTICE",
        }
        second_paths = {"Cargo.toml", "crates/second/src/lib.rs", "legal/LICENSE"}
        self.assertEqual(
            verified,
            [
                (self.repository, {name: self.originals[name] for name in paths})
                for paths in (first_paths, second_paths)
            ],
        )
        self.assertEqual(reads, Counter(dict.fromkeys(first_paths | second_paths, 1)))
        self.assertEqual(
            [cwd for cwd, args in self.commands if args[0] == "rev-parse"],
            [self.repository / "crates/first", self.repository / "crates/second"],
        )
        for command in ("status", "ls-tree"):
            self.assertEqual(
                [cwd for cwd, args in self.commands if command in args], [self.repository]
            )

    def test_same_revision_in_nested_checkout_has_its_own_status_and_tree(self):
        nested = self.repository / "generated/checkout"
        nested.parent.mkdir()
        fixture_git(self.repository, "clone", "--quiet", "--no-local", ".", str(nested))
        first, second = self.requests
        requests = [first, (nested / "crates/second", self.revision, ()), second]
        verified = verify_checkouts(requests, self.git)
        self.assertEqual([root for root, _ in verified], [self.repository, nested, self.repository])
        self.assertEqual(verified[1][1], {"crates/second/src/lib.rs": b"Second crate\n"})
        for command in ("status", "ls-tree"):
            self.assertEqual(
                [cwd for cwd, args in self.commands if command in args], [self.repository, nested]
            )
        (nested / "README.md").write_bytes(b"Dirty unselected file\n")
        with self.assertRaisesRegex(ValueError, "must be clean"):
            verify_checkouts(requests, self.git)

    def test_rejects_ignored_uncommitted_inputs_only_when_selected(self):
        ignored = self.repository / "generated/NOTICE"
        ignored.parent.mkdir()
        ignored.write_bytes(b"Uncommitted notice\n")
        verify_checkouts(self.requests, self.git)
        crate, revision, extras = self.requests[0]
        request = (crate, revision, (*extras, "generated/NOTICE"))
        with self.assertRaisesRegex(ValueError, "uncommitted build inputs"):
            verify_checkouts([request], self.git)
        selected = crate / "generated"
        selected.mkdir()
        (selected / "code.rs").write_bytes(b"Uncommitted crate source\n")
        with self.assertRaisesRegex(ValueError, "uncommitted build inputs"):
            verify_checkouts(self.requests, self.git)

    def test_rejects_modified_shared_bytes_even_when_status_is_clean(self):
        relative = "legal/LICENSE"
        fixture_git(self.repository, "update-index", "--assume-unchanged", relative)
        (self.repository / relative).write_bytes(b"Edited license\n")
        self.assertEqual(fixture_git(self.repository, "status", "--porcelain=v1"), "?? .cargo-ok")
        with self.assertRaisesRegex(ValueError, "bytes differ from the pinned commit"):
            verify_checkouts(self.requests, self.git)

    def test_rejects_wrong_head_for_a_crate_sharing_the_checkout(self):
        wrong_pin = "a" * 40
        second, _, extras = self.requests[1]
        with self.assertRaisesRegex(ValueError, "differs from its locked revision"):
            verify_checkouts([self.requests[0], (second, wrong_pin, extras)], self.git)

    def test_notice_batch_shares_discovery_and_reads_but_preserves_crate_ownership(self):
        originals = {
            "LICENSE": b"Workspace license\r\n",
            "crates/first/NOTICE": b"First crate notice\r\n",
            "crates/second/vendor/COPYRIGHT": b"Second crate copyright\r\n",
            "sibling/NOTICE": b"Unselected notice\n",
        }
        revision = self.commit_files(originals)
        first = self.repository / "crates/first"
        second = self.repository / "crates/second"
        requests = [
            (first, revision, "../../legal/NOTICE"),
            (second, revision, "../../LICENSE"),
            (first, revision, None),
        ]
        reads = Counter()
        read_bytes = Path.read_bytes

        def read(path):
            reads[path.relative_to(self.repository).as_posix()] += 1
            return read_bytes(path)

        with patch.object(Path, "read_bytes", read):
            notices = git_notice_files_batch(requests, git=self.git)
        self.assertEqual(
            Counter((cwd, args[0]) for cwd, args in self.commands),
            {
                (first, "rev-parse"): 2,
                (second, "rev-parse"): 1,
                (self.repository, "status"): 1,
                (self.repository, "ls-tree"): 1,
                (self.repository, "--literal-pathspecs"): 1,
            },
        )
        expected_paths = [
            ["LICENSE", "crates/first/NOTICE", "legal/NOTICE"],
            ["LICENSE", "crates/second/vendor/COPYRIGHT"],
            ["LICENSE", "crates/first/NOTICE"],
        ]
        self.assertEqual([list(files) for files in notices], expected_paths)
        self.assertEqual(
            notices,
            [
                {path: (self.originals | originals)[path] for path in paths}
                for paths in expected_paths
            ],
        )
        self.assertEqual(
            notices,
            [
                git_notice_files(crate, pin, license_file, git=inspection_runner(crate, os.environ))
                for crate, pin, license_file in requests
            ],
        )
        self.assertEqual(reads["Cargo.toml"], 2)  # Once for discovery, once for verification.
        self.assertEqual(reads["LICENSE"], 1)
        self.assertEqual(reads["crates/first/NOTICE"], 1)
        self.assertEqual(reads["legal/NOTICE"], 1)
        self.assertNotIn("sibling/NOTICE", reads)

    def test_nearest_workspace_controls_paths_and_explicit_license(self):
        originals = {
            "LICENSE": b"Outer license\n",
            "nested/Cargo.toml": b'[workspace]\nmembers = ["member"]\n',
            "nested/member/NOTICE": b"Nested notice\n",
        }
        revision = self.commit_files(originals)
        outer = self.repository / "crates/first"
        nested = self.repository / "nested/member"
        notices = git_notice_files_batch(
            [(outer, revision, None), (nested, revision, "NOTICE")], git=self.git
        )
        self.assertEqual(
            notices, [{"LICENSE": b"Outer license\n"}, {"member/NOTICE": b"Nested notice\n"}]
        )
        self.assertEqual(
            [args[-1] for _, args in self.commands if args[0] == "ls-tree"],
            [revision, f"{revision}:nested"],
        )
        for path, message in (
            ("../../LICENSE", "Unsafe upstream notice"),
            ("MISSING", "license-file is missing"),
        ):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, message):
                git_notice_files_batch(
                    [(outer, revision, None), (nested, revision, path)], git=self.git
                )

    def test_no_ancestor_workspace_keeps_notice_paths_relative_to_crate(self):
        revision = self.commit_files(
            {
                "Cargo.toml": b'[package]\nname = "outer"\n',
                "LICENSE": b"Unrelated outer license\n",
                "crates/first/NOTICE": b"Crate notice\n",
            }
        )
        crate = self.repository / "crates/first"
        self.assertEqual(
            git_notice_files_batch([(crate, revision, None)], git=self.git),
            [{"NOTICE": b"Crate notice\n"}],
        )

    def test_notice_batch_rejects_manifest_bytes_that_changed_after_discovery(self):
        path = self.repository / "Cargo.toml"
        fixture_git(self.repository, "update-index", "--assume-unchanged", path.name)
        path.write_bytes(b'[package]\nname = "fixture"\n')

        def git(cwd, operation, *arguments):
            if operation == "Git source tree":
                path.write_bytes(self.originals[path.name])
            return self.git(cwd, operation, *arguments)

        requests = [(crate, pin, None) for crate, pin, _ in self.requests]
        with self.assertRaisesRegex(ValueError, "manifest used to select notices"):
            git_notice_files_batch(requests, git=git)


class InheritedNoticeTests(unittest.TestCase):
    directory = "ThirdParty/LicenseKit"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.producer = self.root / "producer"
        self.upstream = self.root / "upstream"
        for repository in (self.producer, self.upstream):
            notice = repository / self.directory
            (notice / "nested").mkdir(parents=True)
            (notice / "LICENSE").write_bytes(b"Original license\r\n")
            (notice / "nested/NOTICE").write_bytes(b"Original attribution\r\n")
            (repository / ".gitattributes").write_bytes(b"ThirdParty/** -text\n")
            (repository / "README.md").write_text(f"{repository.name}\n", encoding="utf-8")
            fixture_git(repository, "init", "--quiet", "--object-format=sha1")
            self.commit(repository)
        self.upstream_revision = fixture_git(self.upstream, "rev-parse", "HEAD")

    def commit(self, repository):
        fixture_git(repository, "add", "--all")
        fixture_git(repository, "commit", "--quiet", "-m", "Fixture")

    def verify(self, *, upstream=None):
        commands = []

        def git(cwd, operation, *arguments, **options):
            commands.append((cwd, arguments))
            return inspection_runner(cwd, os.environ)(operation, *arguments, **options)

        verify_inherited_notice_tree(
            self.producer,
            fixture_git(self.producer, "rev-parse", "HEAD"),
            upstream or self.upstream,
            self.upstream_revision,
            self.directory,
            git=git,
        )
        return commands

    def test_matching_notice_tree_uses_the_pinned_bare_source_revision(self):
        (self.upstream / self.directory / "nested/NOTICE").write_bytes(b"Later attribution\n")
        self.commit(self.upstream)
        self.verify()
        mirror = self.root / "upstream.git"
        fixture_git(
            self.root,
            "clone",
            "--quiet",
            "--bare",
            "--no-local",
            "--",
            str(self.upstream),
            str(mirror),
        )
        self.verify(upstream=mirror)

    def test_batches_binary_notice_bytes_and_ignores_unrelated_siblings(self):
        for repository in (self.producer, self.upstream):
            (repository / self.directory / "nested/著作 権#.txt").write_bytes(b"notice\0\xff\r\n")
            self.commit(repository)
        (self.upstream / "ThirdParty/OtherLicense").write_bytes(b"Unrelated notice\n")
        self.commit(self.upstream)
        self.upstream_revision = fixture_git(self.upstream, "rev-parse", "HEAD")

        commands = self.verify()

        trees = [cwd for cwd, args in commands if "ls-tree" in args]
        self.assertEqual(trees, [self.producer / self.directory, self.upstream])
        self.assertEqual(
            [(cwd, args) for cwd, args in commands if args[0] == "cat-file"],
            [(self.upstream, ("cat-file", "--batch"))],
        )

    def test_rejects_upstream_blob_bytes_even_when_the_tree_matches(self):
        relative = f"{self.directory}/nested/NOTICE"
        oid = fixture_git(self.upstream, "rev-parse", f"{self.upstream_revision}:{relative}")
        loose = self.upstream / ".git/objects" / oid[:2] / oid[2:]
        original = (self.upstream / relative).read_bytes()
        changed = b"X" + original[1:]
        loose.chmod(0o600)
        loose.write_bytes(zlib.compress(b"blob %d\0" % len(changed) + changed))

        with self.assertRaisesRegex(ValueError, "notice tree differs"):
            self.verify()

    def test_rejects_notice_directory_owned_by_a_nested_checkout(self):
        notice = self.producer / self.directory
        shutil.rmtree(notice)
        fixture_git(
            self.root, "clone", "--quiet", "--no-local", "--", str(self.producer), str(notice)
        )

        with self.assertRaisesRegex(ValueError, "must belong to the producer checkout"):
            self.verify()

    def test_matching_notice_tree_requires_a_nonempty_license(self):
        for license_bytes in (None, b""):
            with self.subTest(license_bytes=license_bytes):
                for repository in (self.producer, self.upstream):
                    license_path = repository / self.directory / "LICENSE"
                    if license_bytes is None:
                        license_path.unlink()
                    else:
                        license_path.write_bytes(license_bytes)
                    self.commit(repository)
                self.upstream_revision = fixture_git(self.upstream, "rev-parse", "HEAD")
                with self.assertRaisesRegex(ValueError, "nonempty LICENSE"):
                    self.verify()

    def test_different_nested_notice_bytes_fail_in_a_clean_checkout(self):
        (self.producer / self.directory / "nested/NOTICE").write_bytes(b"Original attribution\n")
        self.commit(self.producer)
        with self.assertRaisesRegex(ValueError, "notice tree differs"):
            self.verify()

    def test_extra_committed_notice_fails(self):
        (self.producer / self.directory / "EXTRA").write_bytes(b"Extra attribution\n")
        self.commit(self.producer)
        with self.assertRaisesRegex(ValueError, "notice tree differs"):
            self.verify()

    def test_ignored_extra_notice_fails(self):
        relative = f"{self.directory}/EXTRA"
        (self.producer / ".git/info/exclude").write_text(f"/{relative}\n", encoding="utf-8")
        (self.producer / relative).write_bytes(b"Extra attribution\n")
        self.assertEqual(fixture_git(self.producer, "status", "--porcelain=v1"), "")
        with self.assertRaisesRegex(ValueError, "uncommitted build inputs"):
            self.verify()

    def test_modified_notice_bytes_fail_even_when_git_status_is_clean(self):
        relative = f"{self.directory}/nested/NOTICE"
        fixture_git(self.producer, "update-index", "--assume-unchanged", relative)
        (self.producer / relative).write_bytes(b"Modified attribution\n")
        self.assertEqual(fixture_git(self.producer, "status", "--porcelain=v1"), "")
        with self.assertRaisesRegex(ValueError, "bytes differ from the pinned commit"):
            self.verify()
