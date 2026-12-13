"""The Swift fixture sees only distributed inputs and fresh, disposable build state."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sdk_tooling.consumers import swiftpm
from tests.filesystem_fixtures import symlink_or_skip
from tests.git_fixtures import fixture_git


class SwiftConsumerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temporary).resolve()
        self.sdk = self.root / "developer-sdk"
        self.fixture = self.root / "fixture"
        self.work = self.root / "work"
        self.work.mkdir()
        self.write(self.sdk, "Package.swift", b"SDK manifest")
        self.write(self.sdk, "Sources/Library/Library.swift", b"public API")
        self.write(self.sdk, "Sources/Library/Assets.bundle/value", b"resource bytes")
        self.write(self.sdk, "ThirdParty/NOTICE.txt", b"original upstream notice\n")
        self.write(self.sdk, "Artifacts/Native.framework/Versions/A/Native", b"native bytes")
        self.write(
            self.fixture, "Package.swift", b"SDK-owned manifest with ../sdk product selection"
        )
        self.write(self.fixture, "Sources/Fixture/main.swift", b"SDK-owned assertions")
        self.inputs = ("Package.swift", "Sources", "Artifacts", "ThirdParty")
        self.calls = []
        self.environment = self.enterContext(patch.dict(os.environ))
        os.environ.pop("GIT_CONFIG_GLOBAL", None)

    @staticmethod
    def write(root, name, data):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def command(self, argv, **options):
        self.calls.append((argv, options))
        if "show-dependencies" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "path": str(options["cwd"]),
                        "dependencies": [
                            {"path": str(options["cwd"].parent / "sdk"), "dependencies": []}
                        ],
                    }
                ),
            )
        if "--show-bin-path" in argv:
            scratch = Path(argv[argv.index("--scratch-path") + 1])
            return subprocess.CompletedProcess(argv, 0, stdout=str(scratch / "products") + "\n")
        if "build" in argv:
            scratch = Path(argv[argv.index("--scratch-path") + 1])
            for name in ("Fixture", "Second"):
                self.write(scratch / "debug", name, b"built executable")
        return subprocess.CompletedProcess(argv, 0)

    def check(self, **options):
        swiftpm.run_swift_consumer(
            root=self.sdk,
            inputs=self.inputs,
            fixture=self.fixture,
            executables=options.pop("executables", ("Fixture",)),
            work_parent=self.work,
            runner=options.pop("runner", self.command),
            **options,
        )

    def test_installed_tree_preserves_native_links_resources_notices_and_fixture_policy(self):
        symlink_or_skip(
            self,
            self.sdk / "Artifacts/Native.framework/Versions/Current",
            Path("A"),
            target_is_directory=True,
        )
        symlink_or_skip(
            self, self.sdk / "Artifacts/Native.framework/Native", Path("Versions/Current/Native")
        )
        for name in ("tools/private.py", "crates/core/src/lib.rs", ".git/config", ".build/cache"):
            self.write(self.sdk, name, b"developer only")
        self.write(self.sdk, "Sources/Library/.build/stale.swift", b"cached")
        for name in ("bin", "obj", "build", "tools", "crates", "target"):
            self.write(self.sdk, "Sources/Library/Assets.bundle/" + name, b"installed resource")
        self.write(self.fixture, ".build/stale", b"cached")

        def inspect(argv, **options):
            consumer = options["cwd"]
            installed = consumer.parent / "sdk"
            self.assertEqual(
                (consumer / "Package.swift").read_bytes(),
                (self.fixture / "Package.swift").read_bytes(),
            )
            for name in (
                "Package.swift",
                "Sources/Library/Library.swift",
                "Sources/Library/Assets.bundle/value",
                "Artifacts/Native.framework/Native",
                "ThirdParty/NOTICE.txt",
            ):
                self.assertEqual((installed / name).read_bytes(), (self.sdk / name).read_bytes())
            self.assertTrue((installed / "Artifacts/Native.framework/Native").is_symlink())
            for name in ("bin", "obj", "build", "tools", "crates", "target"):
                self.assertEqual(
                    (installed / "Sources/Library/Assets.bundle" / name).read_bytes(),
                    b"installed resource",
                )
            for name in ("tools", "crates", ".git", ".build", "Sources/Library/.build"):
                self.assertFalse((installed / name).exists())
            self.assertFalse((consumer / ".build").exists())
            return self.command(argv, **options)

        self.check(runner=inspect)
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertFalse((self.sdk / ".swiftpm").exists())

    def test_preserves_developer_home_while_isolating_swift_state_and_tools(self):
        inherited = {
            "HOME": "/developer/home",
            "CFFIXED_USER_HOME": "/developer/core-foundation-home",
            "PATH": "/developer/cargo/bin:/developer/tooling/bin",
            "DEVELOPER_DIR": "/Applications/Selected Xcode.app/Contents/Developer",
            "DYLD_FRAMEWORK_PATH": "/developer/native",
            "LD_LIBRARY_PATH": "/developer/native",
            "PRESET_DOCUMENTS_NATIVE_LIBRARY": "/developer/lib.dylib",
            "SDKROOT": "/developer/sdk",
            "SWIFT_EXEC": "/developer/swift",
            "SWIFTPM_BUILD_DIR": "/developer/build",
            "SWIFTPM_MODULECACHE_OVERRIDE": "/developer/modules",
            "CPATH": "/developer/headers",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "unsafe",
            "GIT_CONFIG_VALUE_0": "value",
        }
        os.environ.update(inherited)
        self.check()
        self.assertEqual(len(self.calls), 3)
        graph, build, execute = self.calls
        self.assertEqual(graph[0][:3], ["/usr/bin/xcrun", "swift", "package"])
        self.assertEqual(graph[0][-3:], ["show-dependencies", "--format", "json"])
        self.assertEqual(build[0][:3], ["/usr/bin/xcrun", "swift", "build"])
        self.assertNotIn("--build-system", build[0])
        for option in ("--scratch-path", "--cache-path", "--config-path", "--security-path"):
            self.assertTrue(Path(build[0][build[0].index(option) + 1]).is_relative_to(self.work))
        self.assertIn("--disable-dependency-cache", build[0])
        scratch = build[0][build[0].index("--scratch-path") + 1]
        for argv, _ in (graph, build):
            self.assertEqual(argv[argv.index("--scratch-path") + 1], scratch)
            self.assertEqual(argv[argv.index("--manifest-cache") + 1], "local")
        self.assertIn("-strict-concurrency=complete", build[0])
        self.assertIn("-warnings-as-errors", build[0])
        self.assertNotIn("--force-resolved-versions", build[0])
        self.assertTrue(Path(execute[0][0]).is_relative_to(self.work))
        env = build[1]["env"]
        for _, options in self.calls:
            self.assertIs(options["env"], env)
            self.assertTrue(options["check"])
        for key in inherited.keys() - {"HOME", "CFFIXED_USER_HOME", "PATH", "DEVELOPER_DIR"}:
            self.assertNotIn(key, env)
        for key in ("HOME", "CFFIXED_USER_HOME"):
            self.assertEqual(env[key], inherited[key])
        self.assertFalse((build[1]["cwd"].parent / "home").exists())
        self.assertEqual(env["DEVELOPER_DIR"], inherited["DEVELOPER_DIR"])
        self.assertEqual(env["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
        for key in ("XDG_CACHE_HOME", "XDG_CONFIG_HOME", "TMPDIR", "SWIFT_MODULECACHE_PATH"):
            self.assertTrue(Path(env[key]).is_relative_to(self.work))
        self.assertEqual(list(self.work.iterdir()), [])

    def test_swift_build_selection_keeps_dependency_warnings_nonfatal(self):
        self.check(build_system="swiftbuild", warnings_as_errors=False)
        self.assertEqual(len(self.calls), 3)
        for argv, _ in self.calls[:2]:
            backend = argv.index("--build-system")
            self.assertEqual(argv[backend + 1], "swiftbuild")
            self.assertIn("-strict-concurrency=complete", argv)
            self.assertNotIn("-warnings-as-errors", argv)

    def test_selects_local_frameworks_only_from_declared_inputs(self):
        key = "SDK_TOOLING_LOCAL_FRAMEWORKS"
        os.environ[key] = "inherited"
        self.check()
        for _, options in self.calls:
            self.assertEqual(options["env"][key], "1")

        self.calls.clear()
        self.inputs = tuple(name for name in self.inputs if name != "Artifacts")
        self.check()
        for _, options in self.calls:
            self.assertNotIn(key, options["env"])

    def test_does_not_invent_a_core_foundation_home_override(self):
        os.environ.pop("CFFIXED_USER_HOME", None)
        self.check()
        for _, options in self.calls:
            self.assertNotIn("CFFIXED_USER_HOME", options["env"])

    def test_contributor_runs_the_installed_products_without_dependency_policy(self):
        self.write(self.sdk, "Package.resolved", b"distribution policy")
        self.write(self.fixture, "Package.resolved", b"fixture policy")
        self.write(self.fixture, "test-input", b"not a contributor input")
        git_config = self.write(self.root, "gitconfig", b"job policy")
        os.environ["GIT_CONFIG_GLOBAL"] = str(git_config)

        def inspect(argv, **options):
            self.assertEqual(argv[:3], ["/usr/bin/xcrun", "swift", "run"])
            self.assertEqual(argv[-1], "Fixture")
            self.assertNotIn("--force-resolved-versions", argv)
            installed_fixture = options["cwd"]
            self.assertEqual(
                sorted(path.name for path in installed_fixture.iterdir()),
                ["Package.swift", "Sources"],
            )
            self.assertEqual(Path(options["env"]["GIT_CONFIG_GLOBAL"]).read_bytes(), b"")
            return self.command(argv, **options)

        self.check(runner=inspect, verify_dependencies=False)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(list(self.work.iterdir()), [])

    def test_root_pins_and_explicit_mirrors_survive_at_consumer_root_without_rewriting(self):
        pins = b'{"version":3,"pins":[{"revision":"immutable-dependency"}]}\n'
        mirrors = (
            b'{"version":1,"object":[{"original":"remote","mirror":"file:///job/local.git"}]}\n'
        )
        self.write(self.sdk, "Package.resolved", pins)
        self.write(self.sdk, ".swiftpm/configuration/mirrors.json", mirrors)
        git_config = self.write(
            self.root, "job/gitconfig", b'[url "file:///job/local.git"]\n insteadOf = remote\n'
        )
        os.environ["GIT_CONFIG_GLOBAL"] = str(git_config)

        def inspect(argv, **options):
            consumer = options["cwd"]
            self.assertEqual((consumer / "Package.resolved").read_bytes(), pins)
            self.assertEqual(
                (consumer / ".swiftpm/configuration/mirrors.json").read_bytes(), mirrors
            )
            self.assertEqual(
                Path(options["env"]["GIT_CONFIG_GLOBAL"]).read_bytes(), git_config.read_bytes()
            )
            self.assertNotEqual(Path(options["env"]["GIT_CONFIG_GLOBAL"]), git_config)
            if "build" in argv:
                self.assertIn("--force-resolved-versions", argv)
            return self.command(argv, **options)

        self.check(runner=inspect)
        self.assertEqual((self.sdk / "Package.resolved").read_bytes(), pins)

    def test_conflicting_fixture_pins_fail_and_cleanup_before_any_build(self):
        self.write(self.sdk, "Package.resolved", b"sdk pins")
        self.write(self.fixture, "Package.resolved", b"other pins")
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            self.check()
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.work.iterdir()), [])

    def test_explicit_git_and_swift_mirrors_do_not_require_user_configuration(self):
        git_config = self.write(self.root, "explicit/gitconfig", b"explicit Git policy")
        mirror = self.write(self.root, "explicit/mirrors.json", b"explicit Swift policy")

        def inspect(argv, **options):
            self.assertEqual(
                Path(options["env"]["GIT_CONFIG_GLOBAL"]).read_bytes(), git_config.read_bytes()
            )
            self.assertEqual(
                (options["cwd"] / ".swiftpm/configuration/mirrors.json").read_bytes(),
                mirror.read_bytes(),
            )
            return self.command(argv, **options)

        self.check(
            runner=inspect, verify_dependencies=False, git_config=git_config, mirror_config=mirror
        )
        self.assertIn("show-dependencies", self.calls[0][0])

    def test_stages_only_a_cached_version_tag_matching_the_consumer_lock(self):
        location = "https://example.invalid/Dependency.git"
        dependency = self.root / "dependency"
        dependency.mkdir()
        fixture_git(dependency, "init", "--quiet", "--object-format=sha1")
        fixture_git(dependency, "commit", "--allow-empty", "--quiet", "-m", "Earlier")
        fixture_git(dependency, "commit", "--allow-empty", "--quiet", "-m", "Pinned")
        revision = fixture_git(dependency, "rev-parse", "HEAD")
        fixture_git(dependency, "tag", "-a", "v1.0.0", "-m", "Pinned version")
        fixture_git(dependency, "commit", "--allow-empty", "--quiet", "-m", "Newer")
        other = fixture_git(dependency, "rev-parse", "HEAD")
        fixture_git(dependency, "tag", "1.1.0")
        repositories = self.sdk / ".build/repositories"
        repositories.mkdir(parents=True)
        cache = repositories / "Dependency-cache"
        fixture_git(dependency, "clone", "--quiet", "--bare", str(dependency), str(cache))
        fixture_git(cache, "remote", "set-url", "origin", location)
        refs = fixture_git(cache, "show-ref")
        policy = Path(".swiftpm/configuration/mirrors.json")

        for pinned in (revision, other):
            with self.subTest(pinned=pinned):
                lockfile = json.dumps(
                    {
                        "version": 3,
                        "pins": [
                            {
                                "kind": "remoteSourceControl",
                                "location": location,
                                "state": {"version": "1.0.0", "revision": pinned},
                            }
                        ],
                    }
                ).encode()
                self.write(self.sdk, "Package.resolved", lockfile)

                def inspect(argv, **options):
                    consumer = options["cwd"]
                    self.assertEqual((consumer / "Package.resolved").read_bytes(), lockfile)
                    if len(argv) > 1:
                        self.assertIn("--force-resolved-versions", argv)
                    if pinned == revision:
                        (mirror,) = json.loads((consumer / policy).read_bytes())["object"]
                        self.assertEqual(mirror["original"], location)
                        repository = Path.from_uri(mirror["mirror"])
                        self.assertTrue(repository.is_relative_to(consumer.parent))
                        self.assertEqual(
                            fixture_git(repository, "rev-parse", "--is-shallow-repository"), "true"
                        )
                        self.assertEqual(fixture_git(repository, "tag", "--list"), "v1.0.0")
                        self.assertEqual(fixture_git(repository, "rev-list", "--all"), revision)
                        self.assertFalse((repository / "objects/info/alternates").exists())
                    else:
                        self.assertFalse((consumer / policy).exists())
                    return self.command(argv, **options)

                self.check(runner=inspect)
                self.assertFalse((self.sdk / policy).exists())
                self.assertEqual(fixture_git(cache, "show-ref"), refs)
                self.assertEqual(list(self.work.iterdir()), [])

    def test_escaping_relative_and_absolute_links_fail_before_any_build(self):
        for target in (
            str(self.sdk / "Sources/Library/Library.swift"),
            "../../../../developer-sdk/Sources/Library/Library.swift",
        ):
            with self.subTest(target=target):
                link = self.sdk / "Sources/Library/linked.swift"
                symlink_or_skip(self, link, Path(target))
                try:
                    with self.assertRaises((ValueError, FileNotFoundError)):
                        self.check()
                finally:
                    link.unlink()
                self.assertEqual(self.calls, [])
                self.assertEqual(list(self.work.iterdir()), [])

    def test_declaring_developer_inputs_is_rejected(self):
        for name in ("tools", "crates", "target", "../outside", str(self.sdk)):
            with self.subTest(name=name):
                self.inputs = ("Package.swift", name)
                with self.assertRaisesRegex(ValueError, "exclude developer trees"):
                    self.check()
                self.assertEqual(self.calls, [])
                self.assertEqual(list(self.work.iterdir()), [])

    def test_build_and_runtime_failures_remove_disposable_source_and_cache(self):
        for stage in ("build", "runtime"):
            with self.subTest(stage=stage):
                self.calls.clear()

                def failed(argv, **options):
                    if (stage == "build" and "build" in argv) or (
                        stage == "runtime" and len(argv) == 1
                    ):
                        self.write(options["cwd"].parent, "cache/partial", b"failed output")
                        raise subprocess.CalledProcessError(1, argv)
                    return self.command(argv, **options)

                with self.assertRaises(subprocess.CalledProcessError):
                    self.check(runner=failed)
                self.assertEqual(list(self.work.iterdir()), [])
                self.assertTrue((self.sdk / "Package.swift").is_file())

    def test_swift_cannot_select_an_existing_developer_binary_directory(self):
        def escaped(argv, **options):
            if argv[:3] == ["/usr/bin/xcrun", "swift", "build"]:
                scratch = Path(argv[argv.index("--scratch-path") + 1])
                scratch.mkdir()
                symlink_or_skip(self, scratch / "debug", self.sdk, target_is_directory=True)
                return subprocess.CompletedProcess(argv, 0)
            return self.command(argv, **options)

        with self.assertRaisesRegex(ValueError, "fresh scratch tree"):
            self.check(runner=escaped)
        self.assertEqual(list(self.work.iterdir()), [])

    def test_runs_all_products_from_the_build_directory_or_legacy_report(self):
        for alias in (True, False):
            with self.subTest(alias=alias):
                self.calls.clear()

                def built(argv, **options):
                    result = self.command(argv, **options)
                    if (
                        not alias
                        and argv[:3] == ["/usr/bin/xcrun", "swift", "build"]
                        and "--show-bin-path" not in argv
                    ):
                        scratch = Path(argv[argv.index("--scratch-path") + 1])
                        (scratch / "debug").rename(scratch / "products")
                    return result

                self.check(runner=built, executables=("Second", "Fixture"))
                self.assertEqual(
                    sum("--show-bin-path" in argv for argv, _ in self.calls), int(not alias)
                )
                self.assertEqual(
                    [Path(argv[0]).name for argv, _ in self.calls if len(argv) == 1],
                    ["Second", "Fixture"],
                )
                self.assertEqual(list(self.work.iterdir()), [])

    def test_swift_product_cannot_escape_its_built_products(self):
        def escaped(argv, **options):
            result = self.command(argv, **options)
            if argv[:3] == ["/usr/bin/xcrun", "swift", "build"]:
                scratch = Path(argv[argv.index("--scratch-path") + 1])
                product = scratch / "debug/Fixture"
                product.unlink()
                symlink_or_skip(self, product, self.sdk / "Package.swift")
            return result

        with self.assertRaisesRegex(ValueError, "executable escapes"):
            self.check(runner=escaped)
        self.assertFalse(any(len(argv) == 1 for argv, _ in self.calls))

    def test_transitive_local_dependency_cannot_escape_to_developer_checkout(self):
        def escaped(argv, **options):
            if "show-dependencies" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "path": str(options["cwd"]),
                            "dependencies": [{"path": str(self.sdk), "dependencies": []}],
                        }
                    ),
                )
            return self.command(argv, **options)

        with self.assertRaisesRegex(ValueError, "dependency escapes"):
            self.check(runner=escaped)
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.work.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
