"""Verify the standalone Cargo source helper with a real local checkout."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from sdk_tooling.git_context import INSPECTION_OPTIONS, inspection_environment
from sdk_tooling.git_sources import pinned_checkout_root, verify_checkout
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
            env = inspection_environment()

            def verify(path, **options):
                def git(_operation, *args):
                    return subprocess.check_output(
                        ["git", *INSPECTION_OPTIONS, *args],
                        cwd=path,
                        env=env,
                        timeout=10,
                    )

                return verify_checkout(
                    path,
                    revision,
                    git,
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
