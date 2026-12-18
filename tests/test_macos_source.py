import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sdk_tooling.__main__ import main
from sdk_tooling.git_context import inspection_environment
from sdk_tooling.macos_cache import CACHE_DIRECTORY_ENV
from sdk_tooling.macos_source import MacOSSourceCheckout

COMPILER = "1.100.0"
SELECT = ("rustup", "which", "--toolchain", COMPILER, "rustc")
LIST_TARGETS = ("rustup", "target", "list", "--installed", "--toolchain", COMPILER)
PRODUCER = ("mise", "run", "sdk-tooling", "--", "xcframework")
ONLINE_PREPARE = (
    SELECT,
    ("mise", "install", "python", "uv", "cargo:cbindgen"),
    ("mise", "exec", "--", "cargo", "fetch", "--locked"),
    (*PRODUCER, "--ensure"),
)


class MacOSSourceCheckoutTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "mise.toml").touch()
        (self.root / "sdk-tooling.toml").write_text(
            '[tooling]\nrevision = "' + "a" * 40 + '"\n', encoding="utf-8"
        )
        (self.root / "rust-toolchain.toml").write_text(
            f'[toolchain]\nchannel = "{COMPILER}"\n', encoding="utf-8"
        )
        self.compiler = self.root / "toolchain" / "bin" / "rustc"
        self.compiler.parent.mkdir(parents=True)
        self.compiler.touch()
        self.environment = {
            "PATH": "/tools",
            "MISE_DISABLE_TOOLS": "node",
            "MISE_TRUSTED_CONFIG_PATHS": "/trusted",
            "RUSTUP_TOOLCHAIN": "ambient",
        }
        self.commands = []
        self.command_environment = {}
        self.return_codes = {}
        self.stdout = {
            SELECT: str(self.compiler) + "\n",
            LIST_TARGETS: "aarch64-apple-darwin\nx86_64-apple-darwin\n",
        }

        def run(command, *, cwd, env, check, **options):
            self.assertEqual(cwd, self.root)
            self.commands.append(command)
            self.command_environment[command] = env.copy()
            code = self.return_codes.get(command, 0)
            if check and code:
                raise subprocess.CalledProcessError(code, command)
            output = "" if code else self.stdout.get(command, "")
            return subprocess.CompletedProcess(command, code, stdout=output)

        self.enterContext(patch("sdk_tooling.macos_source.subprocess.run", side_effect=run))

    def checkout(self, *, product=None, **settings):
        return MacOSSourceCheckout(
            self.root, environment=self.environment | settings, product=product
        )

    def test_warm_verification_uses_selected_producer_without_installing(self):
        self.assertTrue(self.checkout().verify())
        verify = (*PRODUCER, "--verify")
        self.assertEqual(self.commands, [SELECT, verify])
        environment = self.command_environment[verify]
        self.assertEqual(
            environment["PATH"], os.pathsep.join((str(self.compiler.parent), "/tools"))
        )
        self.assertEqual(environment["RUSTUP_TOOLCHAIN"], COMPILER)
        self.assertEqual(environment["RUSTUP_AUTO_INSTALL"], "0")
        self.assertEqual(environment["MISE_AUTO_INSTALL"], "0")
        self.assertEqual(environment["MISE_SKILLS_AUTO_SYNC"], "false")
        self.assertEqual(environment["MISE_DISABLE_TOOLS"], "node,rust")
        self.assertEqual(
            environment["MISE_TRUSTED_CONFIG_PATHS"],
            os.pathsep.join(("/trusted", str(self.root / "mise.toml"))),
        )

    def test_online_ensure_reuses_verified_outputs_without_installing(self):
        self.checkout().ensure(available=True)
        self.assertEqual(self.commands, [SELECT, (*PRODUCER, "--verify")])

    def test_selected_product_is_used_for_reuse_and_preparation(self):
        report = str(self.root / "receipts.json")
        checkout = self.checkout(product="recognition", SDK_TOOLING_XCFRAMEWORK_RECEIPTS=report)
        producer = (*PRODUCER, "--product", "recognition")
        verify = (*producer, "--verify")
        ensure = (*producer, "--ensure")
        checkout.ensure(available=True)
        self.assertEqual(self.commands, [SELECT, verify])
        self.commands.clear()
        self.return_codes[verify] = 1
        checkout.ensure(available=True)
        self.assertEqual(
            self.commands, [SELECT, verify, LIST_TARGETS, *ONLINE_PREPARE[:-1], ensure]
        )
        self.assertEqual(
            self.command_environment[ensure]["SDK_TOOLING_XCFRAMEWORK_RECEIPTS"], report
        )

    def test_rejects_invalid_product_ids_before_launch(self):
        for product in ("", "--ensure", "recognition/other", "Recognition", 1):
            with (
                self.subTest(product=product),
                self.assertRaisesRegex(ValueError, "Native artifact IDs"),
            ):
                self.checkout(product=product)
        self.assertEqual(self.commands, [])

    def test_key_probe_does_not_change_preparation_state(self):
        checkout = self.checkout()
        environment = checkout.selected_environment()
        self.assertEqual(
            environment["PATH"], os.pathsep.join((str(self.compiler.parent), "/tools"))
        )
        checkout.prepare()
        self.assertEqual(self.commands, [SELECT, LIST_TARGETS, *ONLINE_PREPARE])
        self.assertEqual(self.command_environment[LIST_TARGETS]["PATH"], "/tools")

    def test_producer_failure_is_only_tolerated_when_requested(self):
        checkout = self.checkout()
        verify = (*PRODUCER, "--verify")
        self.return_codes[verify] = 2
        self.assertFalse(checkout.verify(check=False))
        with self.assertRaises(subprocess.CalledProcessError):
            checkout.verify()

    def test_compiler_unavailable_skips_the_producer(self):
        checkout = self.checkout()
        self.return_codes[SELECT] = 1
        self.assertFalse(checkout.verify(check=False))
        with self.assertRaisesRegex(ValueError, "Rust .* is unavailable"):
            checkout.verify()
        self.assertEqual(self.commands, [SELECT, SELECT])

    def test_online_preparation_reuses_an_installed_toolchain_and_targets(self):
        self.checkout().prepare()
        self.assertEqual(self.commands, [LIST_TARGETS, *ONLINE_PREPARE])

    def test_online_preparation_installs_only_the_missing_target(self):
        self.stdout[LIST_TARGETS] = "aarch64-apple-darwin\nwasm32-unknown-unknown\n"
        self.checkout().prepare()
        self.assertEqual(
            self.commands,
            [
                LIST_TARGETS,
                ("rustup", "target", "add", "--toolchain", COMPILER, "x86_64-apple-darwin"),
                *ONLINE_PREPARE,
            ],
        )

    def test_online_preparation_installs_an_unavailable_toolchain_with_both_targets(self):
        self.return_codes[LIST_TARGETS] = 1
        self.checkout().prepare()
        self.assertEqual(
            self.commands,
            [
                LIST_TARGETS,
                (
                    "rustup",
                    "toolchain",
                    "install",
                    COMPILER,
                    "--profile",
                    "minimal",
                    "--no-self-update",
                    "--target",
                    "aarch64-apple-darwin,x86_64-apple-darwin",
                ),
                *ONLINE_PREPARE,
            ],
        )

    def test_offline_preparation_uses_cached_producer_and_dependencies(self):
        checkout = self.checkout(CARGO_NET_OFFLINE="TRUE", UV_OFFLINE="false")
        checkout.ensure(available=True)
        ensure = (*PRODUCER, "--ensure")
        self.assertEqual(self.commands, [SELECT, ensure])
        self.assertEqual(self.command_environment[ensure]["UV_OFFLINE"], "true")
        self.return_codes[SELECT] = 1
        with self.assertRaisesRegex(ValueError, "Rust .* is unavailable"):
            checkout.prepare()
        self.assertEqual(self.commands, [SELECT, ensure, SELECT])

    def test_removes_release_credentials_and_python_overrides(self):
        excluded = {
            "APP_STORE_CONNECT_API_KEY_PATH",
            "DEVELOPER_ID_APPLICATION_CERTIFICATE_PATH",
            "GITHUB_TOKEN",
            "GIT_ASKPASS",
            "NOTARY_KEYCHAIN_PROFILE",
            "PYTHONPATH",
            "SIGNING_KEYCHAIN_PASSWORD",
            "SPARKLE_KEYCHAIN_ACCOUNT",
            "SPARKLE_PRIVATE_KEY_PATH",
            "SSH_AUTH_SOCK",
            "UV_PYTHON",
            "VIRTUAL_ENV",
        }
        checkout = self.checkout(CARGO_HOME="/cargo", **dict.fromkeys(excluded, "fixture"))
        checkout.verify()
        for environment in self.command_environment.values():
            self.assertTrue(excluded.isdisjoint(environment))
            self.assertEqual(environment["CARGO_HOME"], "/cargo")

    def test_requires_unlinked_declarations_and_exact_tool_versions(self):
        mise = self.root / "mise.toml"
        mise.unlink()
        mise.symlink_to("sdk-tooling.toml")
        with self.assertRaisesRegex(ValueError, "ordinary mise.toml"):
            self.checkout()
        mise.unlink()
        mise.touch()
        tooling = self.root / "sdk-tooling.toml"
        good_tooling = tooling.read_text(encoding="utf-8")
        tooling.write_text('[tooling]\nrevision = "main"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Pin the SDK Tooling revision"):
            self.checkout()
        tooling.write_text(good_tooling, encoding="utf-8")
        (self.root / "rust-toolchain.toml").write_text(
            '[toolchain]\nchannel = "stable"\n', encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "Pin the exact Rust release"):
            self.checkout()
        self.assertEqual(self.commands, [])


class PrepareMacOSSourceCommandTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = workspace / "other-checkout-name"
        self.root.mkdir()

        def git(*arguments):
            return subprocess.check_output(
                ["git", "-c", "core.hooksPath=" + os.devnull, *arguments],
                cwd=self.root,
                env=inspection_environment(),
                text=True,
            ).strip()

        git("init", "--quiet")
        git(
            "-c",
            "user.name=SDK Tooling",
            "-c",
            "user.email=tooling@example.test",
            "commit",
            "--quiet",
            "--allow-empty",
            "--no-gpg-sign",
            "-m",
            "SDK source",
        )
        self.revision = git("rev-parse", "HEAD")
        self.command = [
            "prepare-macos-source",
            str(self.root),
            "--package",
            "example-sdk",
            "--revision",
            self.revision,
        ]
        self.directory = str(workspace / "cache")
        self.enterContext(patch.dict(os.environ, {CACHE_DIRECTORY_ENV: self.directory}))
        self.source = self.enterContext(patch("sdk_tooling.macos_source.MacOSSourceCheckout"))
        self.cache = self.enterContext(patch("sdk_tooling.macos_cache.MacOSFrameworkCache"))
        self.manifest = self.enterContext(
            patch(
                "sdk_tooling.manifest.macos_artifacts",
                return_value=[
                    SimpleNamespace(bundle="Example.xcframework", receipt="example.json")
                ],
            )
        )

    def test_prepares_the_declared_products_with_the_shared_cache(self):
        self.assertEqual(main(self.command), 0)
        self.cache.assert_called_once_with(self.directory)
        positional, keywords = self.cache.return_value.prepare.call_args
        self.assertEqual(
            positional,
            (
                self.source.return_value,
                "example-sdk",
                self.revision,
                [("Example.xcframework", "example.json")],
            ),
        )
        self.assertTrue(keywords["verify_source"]())
        self.source.return_value.ensure.assert_not_called()

    def test_uses_the_same_producer_when_the_shared_cache_cannot_prepare(self):
        self.cache.return_value.prepare.return_value = False
        self.assertEqual(main(self.command), 0)
        self.source.return_value.ensure.assert_called_once_with(available=False)

    def test_prepares_and_checks_availability_for_only_the_selected_product(self):
        self.cache.return_value.prepare.return_value = False
        (self.root / ".git/info/exclude").write_text("/Artifacts/\n")
        bundle = self.root / "Artifacts/Example.xcframework"
        bundle.mkdir(parents=True)
        (bundle / "Info.plist").touch()
        (bundle.parent / "example.json").touch()
        self.assertEqual(main([*self.command, "--product", "example"]), 0)
        self.manifest.assert_called_once_with(self.root, product="example")
        self.assertEqual(self.source.call_args.kwargs["product"], "example")
        self.assertEqual(
            self.cache.return_value.prepare.call_args.args[3],
            [("Example.xcframework", "example.json")],
        )
        self.source.return_value.ensure.assert_called_once_with(available=True)

    def test_rejects_dirty_source_or_another_revision_before_preparing(self):
        with self.assertRaisesRegex(ValueError, "specified revision"):
            main([*self.command[:-1], "f" * 40])
        (self.root / "changed").touch()
        with self.assertRaisesRegex(ValueError, "clean checkout"):
            main(self.command)
        self.source.assert_not_called()
        self.cache.assert_not_called()
