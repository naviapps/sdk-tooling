"""Verify repository-owned inputs are passed to the shared SDK checks."""

import argparse
import json
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

from sdk_tooling import sdk_checks


class SDKChecksTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.parser = argparse.ArgumentParser()
        sdk_checks.add_commands(self.parser.add_subparsers(required=True))

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(text), encoding="utf-8")
        return path

    def check(self, *arguments):
        options = self.parser.parse_args(arguments)
        options.handler(options, root=self.root)

    def test_detailed_swift_consumer_uses_owned_fixture_and_inputs(self):
        self.write("Package.swift", "// SDK manifest")
        fixture = self.write(
            "fixtures/consumers/swift/Package.swift", "// consumer manifest"
        ).parent
        self.write(
            "sdk-tooling.toml",
            """
            [checks.swift]
            executable = "SDKConsumer"
            inputs = ["Package.swift"]

            [distribution.macos]
            commands = [["make", "check-distribution"]]
            """,
        )
        with (
            patch("sys.platform", "darwin"),
            patch("sdk_tooling.consumers.swiftpm.run_swift_consumer") as run,
        ):
            self.check(
                "swift-consumer",
                "--distribution",
                "--build-system",
                "swiftbuild",
                "--allow-warnings",
            )
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["root"], self.root)
        self.assertEqual(run.call_args.kwargs["fixture"], fixture)
        self.assertEqual(list(run.call_args.kwargs["inputs"]), ["Package.swift"])
        self.assertEqual(list(run.call_args.kwargs["executables"]), ["SDKConsumer"])
        self.assertTrue(run.call_args.kwargs["verify_dependencies"])
        self.assertEqual(run.call_args.kwargs["build_system"], "swiftbuild")
        self.assertFalse(run.call_args.kwargs["warnings_as_errors"])

    def test_swift_dependency_verification_is_opt_in_per_sdk(self):
        for enabled in (False, True):
            with self.subTest(verify_dependencies=enabled):
                self.write(
                    "sdk-tooling.toml",
                    '[checks.swift]\nexecutable = "Example"\ninputs = ["Package.swift"]\n'
                    f"verify_dependencies = {str(enabled).lower()}\n",
                )
                with (
                    patch("sys.platform", "darwin"),
                    patch("sdk_tooling.consumers.swiftpm.run_swift_consumer") as run,
                ):
                    self.check("swift-consumer")
                self.assertEqual(run.call_args.kwargs["verify_dependencies"], enabled)

    def test_installed_consumer_resolves_cargo_pins_and_supplies_owned_c_options(self):
        self.write("Artifacts/CExample.framework/Headers/example.h", "/* SDK header */")
        self.write(
            "Cargo.toml",
            """
            [workspace.dependencies]
            support-crate = { git = "https://github.com/sdk-team/support-crate.git", rev = "abc" }
            """,
        )
        self.write(
            "Cargo.lock",
            """
            version = 4
            [[package]]
            name = "tokio"
            version = "1.49.0"
            source = "registry+https://github.com/rust-lang/crates.io-index"

            [[package]]
            name = "tokio"
            version = "0.1.0"
            """,
        )
        self.write(
            "sdk-tooling.toml",
            """
            [checks.rust_c]
            git_url = "https://github.com/sdk-team/example-sdk.git"
            rust_packages = ["example-sdk"]
            rust_git_dependencies = ["support-crate"]
            rust_registry_dependencies = {tokio = ["rt"]}
            rust_inherited_notice = {package = "support-crate", directory = "ThirdParty/Example"}

            [checks.rust_c.c]
            framework = "Artifacts/CExample.framework"
            header = "example.h"
            options = {path = "{owned}/document.preset", maximumByteCount = 4096}
            """,
        )
        with patch("sdk_tooling.consumers.rust_c.check_installed") as check_installed:
            self.check("rust-c-consumers", "--language", "c", "--revision", "a" * 40)
        check_installed.assert_called_once()
        options = check_installed.call_args.kwargs
        self.assertEqual(options["root"], self.root)
        self.assertEqual(options["args"].language, ["c"])
        self.assertEqual(options["args"].revision, "a" * 40)
        self.assertEqual(options["git_url"], "https://github.com/sdk-team/example-sdk.git")
        self.assertEqual(list(options["rust_packages"]), ["example-sdk"])
        self.assertEqual(
            options["rust_git_dependencies"],
            {
                "support-crate": {
                    "git": "https://github.com/sdk-team/support-crate.git",
                    "rev": "abc",
                }
            },
        )
        self.assertEqual(
            options["rust_registry_dependencies"],
            {"tokio": {"version": "=1.49.0", "features": ["rt"]}},
        )
        self.assertEqual(options["rust_inherited_notice"], ("support-crate", "ThirdParty/Example"))
        self.assertEqual(options["framework"], "Artifacts/CExample.framework")
        self.assertEqual(options["header"], "example.h")
        client, owned = self.root / "client", self.root / "owned"
        client.mkdir()
        owned.mkdir()
        (options_file,) = options["c_arguments"](client, owned)
        self.assertEqual(options_file, client / "file-options.json")
        self.assertEqual(
            json.loads(options_file.read_text(encoding="utf-8")),
            {"path": f"{owned}/document.preset", "maximumByteCount": 4096},
        )

    def test_installed_consumer_reads_mode_selection_and_policy(self):
        manifest = self.write(
            "sdk-tooling.toml",
            """
            [checks.rust_c]
            git_url = "https://github.com/sdk-team/example-sdk.git"
            rust_packages = ["example-sdk", "example-codec"]
            rust_excluded_package_affixes = [{prefix = "example-", suffix = "-ffi"}]

            [checks.rust_c.rust_modes.base]
            packages = ["example-sdk"]
            excluded_packages = ["compression"]
            excluded_features = {example-codec = ["compress"]}

            [checks.rust_c.rust_modes.compressed]
            features = ["compressed"]
            packages = ["example-sdk", "example-codec"]
            required_packages = ["compression"]
            required_features = {example-codec = ["compress"]}
            """,
        )
        with patch("sdk_tooling.consumers.rust_c.check_installed") as check_installed:
            self.check("rust-c-consumers", "--language", "rust")
        modes = check_installed.call_args.kwargs["rust_modes"]
        self.assertEqual(tuple(modes), ("base", "compressed"))
        self.assertEqual(modes["base"].features, ())
        self.assertEqual(modes["base"].packages, ("example-sdk",))
        self.assertEqual(modes["base"].excluded_packages, ("compression",))
        self.assertEqual(modes["base"].excluded_features, (("example-codec", "compress"),))
        self.assertEqual(modes["compressed"].features, ("compressed",))
        self.assertEqual(modes["compressed"].required_packages, ("compression",))
        self.assertEqual(modes["compressed"].required_features, (("example-codec", "compress"),))
        self.assertTrue(
            all(mode.excluded_package_affixes == (("example-", "-ffi"),) for mode in modes.values())
        )
        without_codec = manifest.read_text(encoding="utf-8").replace(
            'packages = ["example-sdk", "example-codec"]\nrequired',
            'packages = ["example-sdk"]\nrequired',
        )
        manifest.write_text(without_codec, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "must cover the public SDK packages"):
            self.check("rust-c-consumers", "--language", "rust")


if __name__ == "__main__":
    unittest.main()
