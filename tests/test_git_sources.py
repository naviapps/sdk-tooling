"""Verify the standalone Cargo source helper with a real local checkout."""

import os
import tempfile
import unittest
from pathlib import Path

from sdk_tooling.git_sources import git_notice_files, pinned_checkout_root, verify_checkout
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
