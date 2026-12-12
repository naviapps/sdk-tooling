"""Verify repository-owned inputs are passed to the shared SDK checks."""

import argparse
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch
from zipfile import ZipFile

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

    def test_x64_package_consumers_get_each_fixture_and_preserve_user_inputs(self):
        self.write("fixtures/public.cs", "// Public fixture")
        self.write("fixtures/trimming.cs", "// Trimming fixture")
        self.write(
            "sdk-tooling.toml",
            """
            [checks.nuget]
            package_id = "Example.Bindings"
            fixtures = ["fixtures/public.cs", "fixtures/trimming.cs"]
            windows_x64 = true
            """,
        )
        package = self.root / "package.nupkg"
        with ZipFile(package, "w") as archive:
            archive.writestr(
                "Fixture.nuspec",
                "<package><metadata><id>Example.Bindings</id><version>1.0.0</version></metadata></package>",
            )
        dependency = self.write("dependency.nupkg", "Fixture dependency")
        options = self.parser.parse_args(
            ["nuget-consumer", str(package), "--dependency", str(dependency)]
        )
        with (
            patch("sys.platform", "win32"),
            patch("sdk_tooling.consumers.nuget.zipfile.ZipFile", wraps=ZipFile) as inspect,
            patch(
                "sdk_tooling.consumers.nuget.select_dotnet_host",
                return_value=("dotnet", "x64", True),
            ) as host,
            patch("sdk_tooling.nuget.run_isolated_consumer") as check,
        ):
            options.handler(options, root=self.root)
        self.assertEqual(inspect.call_count, 1)
        self.assertEqual(host.call_count, 1)
        self.assertEqual(host.call_args.args[1], "x64")
        self.assertEqual(options.package, package)
        self.assertEqual(options.dependency, [dependency])
        self.assertIsNone(options.windows_architecture)
        self.assertEqual(
            [call.kwargs["source"] for call in check.call_args_list],
            ["// Public fixture", "// Trimming fixture"],
        )
        for call in check.call_args_list:
            self.assertEqual(call.kwargs["packages"], [package, dependency])
            self.assertEqual(
                call.kwargs["expected_package_hashes"],
                {
                    path: hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in (package, dependency)
                },
            )
            self.assertEqual(call.kwargs["runtime"], "win-x64")
            self.assertEqual(call.kwargs["references"], {"Example.Bindings": "1.0.0"})
            self.assertEqual(call.kwargs["work_parent"], self.root / ".native-build/packages")

    def test_nuget_validates_all_fixture_paths_before_running_any(self):
        self.write("fixtures/public.cs", "// Public fixture")
        (self.root / "fixtures/directory.cs").mkdir()
        for invalid in ("fixtures/missing.cs", "fixtures/directory.cs", "../outside.cs"):
            with (
                self.subTest(invalid=invalid),
                patch("sdk_tooling.consumers.nuget.prepare_consumer") as check,
            ):
                self.write(
                    "sdk-tooling.toml",
                    '[checks.nuget]\npackage_id = "Example.Bindings"\n'
                    f'fixtures = ["fixtures/public.cs", "{invalid}"]\n',
                )
                with self.assertRaisesRegex(ValueError, r"nuget\.fixtures"):
                    self.check("nuget-consumer", "package.nupkg")
                check.assert_not_called()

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


if __name__ == "__main__":
    unittest.main()
