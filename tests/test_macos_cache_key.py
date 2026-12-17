"""Check that cache keys describe the selected producer and reject custom builds."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sdk_tooling.macos_cache_key import build_key


@unittest.skipUnless(os.name == "posix", "macOS producer uses POSIX executables and paths")
class MacOSCacheKeyTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.revision = "1" * 40
        self.sysroot = self.workspace / "toolchain"
        self.bin = self.sysroot / "bin"
        self.bin.mkdir(parents=True)
        for name in (
            "mise",
            "git",
            "sh",
            "python",
            "python3",
            "uvx",
            "rustc",
            "cargo",
            "cbindgen",
            "cc",
            "xcrun",
            "codesign",
            "clang",
            "ld",
            "lipo",
            "strip",
        ):
            tool = self.bin / name
            tool.touch(mode=0o700)
        for target in ("aarch64-apple-darwin", "x86_64-apple-darwin"):
            library = self.sysroot / "lib/rustlib" / target / "lib"
            library.mkdir(parents=True)
            (library / "libstd.rlib").touch()
        self.environment = {
            "HOME": str(self.workspace),
            "PATH": str(self.bin),
            "RUSTUP_TOOLCHAIN": "1.100.0",
        }
        self.committed = '[tasks.sdk-tooling]\nrun = "uvx sdk-tooling"'
        self.effective = {}
        self.unset_jobs = False
        self.task = {}
        self.tooling_inputs = {"macos-source": "fixture"}
        self.producer = SimpleNamespace(
            tooling_revision="2" * 40,
            product=None,
            selected_environment=lambda: self.environment.copy(),
        )
        self.set_checkout(self.workspace / "app/desktop-applications")
        self.enterContext(patch("sdk_tooling.macos_cache_key.subprocess.check_output", self.probe))
        lexists = os.path.lexists
        self.enterContext(
            patch(
                "sdk_tooling.macos_cache_key.os.path.lexists",
                side_effect=lambda path: (
                    Path(path).is_relative_to(self.workspace) and lexists(path)
                ),
            )
        )

    def set_checkout(self, root):
        root.mkdir(parents=True)
        (root / "mise.toml").write_text(self.committed)
        self.producer.root = root

    def probe(self, command, *, cwd, env, **_kwargs):
        arguments = command[1:]
        if command[0] == "git":
            return self.committed
        if arguments == ("tasks", "info", "sdk-tooling", "--json"):
            path = str(cwd / "mise.toml")
            return json.dumps(
                {
                    "source": path,
                    "config_sources": [path],
                    "dir": str(cwd),
                    "run": ["uvx sdk-tooling"],
                    "cache": {"enabled": False},
                }
                | self.task
            )
        if arguments == ("settings", "get", "unix_default_inline_shell_args"):
            return "sh -o errexit -c"
        if arguments == ("env", "--json"):
            return json.dumps(self.effective)
        if arguments == ("exec", "--", "/usr/bin/printenv", "CARGO_BUILD_JOBS"):
            if self.unset_jobs:
                raise subprocess.CalledProcessError(1, command)
            return (env | self.effective)["CARGO_BUILD_JOBS"] + "\n"
        if arguments == ("--print", "sysroot"):
            return str(self.sysroot)
        if arguments[:1] == ("--find",):
            return str(self.bin / arguments[1])
        return "native tool version"

    def key(self):
        return build_key(self.producer, self.revision, self.tooling_inputs)

    def test_matches_other_checkouts_with_the_same_effective_tools(self):
        key = self.key()
        self.assertIsNotNone(key)
        self.set_checkout(self.workspace / "actions/.deps/desktop-applications")
        self.environment["MISE_TRUSTED_CONFIG_PATHS"] = str(self.producer.root / "mise.toml")
        self.assertEqual(self.key(), key)

    def test_selected_products_have_distinct_cache_keys(self):
        all_products = self.key()
        self.producer.product = "recognition"
        recognition = self.key()
        self.set_checkout(self.workspace / "actions/.deps/desktop-applications")
        self.assertEqual(self.key(), recognition)
        self.producer.product = "rendering"
        self.assertNotIn(None, keys := {all_products, recognition, self.key()})
        self.assertEqual(len(keys), 3)

    def test_path_order_changes_the_key_only_when_command_lookup_changes(self):
        first = self.workspace / "first"
        second = self.workspace / "second"
        for directory, name in ((first, "tool-a"), (second, "tool-b")):
            directory.mkdir()
            (directory / name).touch(mode=0o700)
        self.effective["PATH"] = os.pathsep.join(map(str, (self.bin, first, second)))
        self.assertIsNotNone(before := self.key())
        self.effective["PATH"] = os.pathsep.join(map(str, (self.bin, second, first)))
        self.assertEqual(self.key(), before)
        (second / "tool-a").touch(mode=0o700)
        reversed_key = self.key()
        self.effective["PATH"] = os.pathsep.join(map(str, (self.bin, first, second)))
        self.assertIsNotNone(reversed_key)
        self.assertNotEqual(self.key(), reversed_key)

    def test_compiler_and_rust_target_changes_invalidate_keys(self):
        key = self.key()
        self.assertIsNotNone(key)
        (self.bin / "rustc").write_text("changed compiler")
        compiler_key = self.key()
        self.assertIsNotNone(compiler_key)
        self.assertNotEqual(compiler_key, key)
        (self.sysroot / "lib/rustlib/x86_64-apple-darwin/lib/libstd.rlib").write_text("new runtime")
        self.assertNotEqual(self.key(), compiler_key)

    def test_cargo_job_count_follows_the_effective_environment(self):
        default = self.key()
        self.assertIsNotNone(default)
        self.environment["CARGO_BUILD_JOBS"] = "2"
        two_jobs = self.key()
        self.assertIsNotNone(two_jobs)
        self.assertNotEqual(two_jobs, default)

        self.environment["CARGO_BUILD_JOBS"] = "3"
        three_jobs = self.key()
        self.assertIsNotNone(three_jobs)
        self.assertNotEqual(three_jobs, two_jobs)
        self.assertNotEqual(three_jobs, default)

        self.set_checkout(self.workspace / "actions/.deps/desktop-applications")
        self.effective["CARGO_BUILD_JOBS"] = "2"
        self.assertEqual(self.key(), two_jobs)

        for jobs in ("02", "+2"):
            with self.subTest(jobs=jobs), patch.dict(self.effective, CARGO_BUILD_JOBS=jobs):
                alternate = self.key()
                self.assertIsNotNone(alternate)
                self.assertNotEqual(alternate, two_jobs)

    def test_cargo_job_count_removed_by_mise_bypasses_cache(self):
        self.environment["CARGO_BUILD_JOBS"] = "2"
        self.assertIsNotNone(self.key())
        self.unset_jobs = True
        self.assertIsNone(self.key())

    def test_unsupported_cargo_job_counts_bypass_cache(self):
        for environment in (self.environment, self.effective):
            for jobs in ("", "0", "-1", "default", "2.0", "٢", "2147483648"):
                with self.subTest(jobs=jobs), patch.dict(environment, CARGO_BUILD_JOBS=jobs):
                    self.assertIsNone(self.key())

    def test_custom_compiler_inputs_and_cargo_configuration_bypass_cache(self):
        self.environment["CARGO_BUILD_JOBS"] = "2"
        self.assertIsNotNone(self.key())
        for environment, name in (
            (self.environment, "RUSTC_WRAPPER"),
            (self.effective, "CARGO_ENCODED_RUSTFLAGS"),
            (self.effective, "SDKROOT"),
            (self.effective, "SOURCE_DATE_EPOCH"),
        ):
            with self.subTest(name=name), patch.dict(environment, {name: "override"}):
                self.assertIsNone(self.key())
        cargo_config = self.producer.root.parent / ".cargo"
        cargo_config.mkdir()
        (cargo_config / "config.toml").touch()
        self.assertIsNone(self.key())

    def test_task_overrides_and_tooling_revision_changes_invalidate_cache(self):
        key = self.key()
        self.assertIsNotNone(key)
        self.producer.tooling_revision = "3" * 40
        self.assertNotEqual(self.key(), key)
        with patch.dict(self.task, {"source": str(self.workspace / "mise.toml")}):
            self.assertIsNone(self.key())
        with patch.dict(self.task, {"tools": {"python": "extra"}}):
            self.assertIsNone(self.key())
        (self.producer.root / "mise.toml").write_text(self.committed + "\n# modified")
        self.assertIsNone(self.key())
