"""Exercise actual delivery, identity verification and isolation with a fake SDK builder."""

import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from sdk_tooling import registry_sources, windows
from sdk_tooling.artifacts import file_sha256, files, hashes
from sdk_tooling.cargo import git_package_identity
from sdk_tooling.consumers import c_framework, rust_c, rust_git, workspace
from sdk_tooling.rust_tools import C_HEADER_SOURCE
from sdk_tooling.xcframework import MACHO_INSPECTOR
from tests.filesystem_fixtures import symlink_or_skip, write_pe

GIT_URL = "https://producer.example.org:8443/team/sdk/fixture.git"
DEPENDENCY_URL = "https://git.example.net/team/libs/dependency"
FRAMEWORK = Path("Artifacts/CFixture.xcframework/macos-arm64_x86_64/CFixture.framework")
HEADER = "fixture.h"
C_RECEIPT = "Artifacts/native-build.json"
FIXTURE_RUSTC_REPORT = "release: 1.99.1\nhost: aarch64-apple-darwin\n"
INSPECTOR_INPUTS = {
    path.as_posix(): file_sha256(Path(__file__).resolve().parents[1] / path)
    for path in (MACHO_INSPECTOR, C_HEADER_SOURCE)
}


class InstalledConsumersTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        architecture = "x64" if os.name == "nt" else None
        env = workspace._environment(work, rust=True, windows_architecture=architecture)
        if architecture:
            env, _ = windows.native_msvc_environment(
                windows.host_architecture(), env, target_architecture=architecture
            )
        root = Path(__file__).resolve().parents[1]
        env["RUSTUP_TOOLCHAIN"] = tomllib.loads((root / "rust-toolchain.toml").read_text())[
            "toolchain"
        ]["channel"]
        env["RUSTUP_AUTO_INSTALL"] = "0"
        cls.verifier = rust_git._prepare_identity_verifier(
            work, "rustc", env, windows.MSVC_TARGETS.get(architecture)
        )

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.prepare_verifier = self.enterContext(
            patch.object(rust_git, "_prepare_identity_verifier", return_value=type(self).verifier)
        )

    def directory(self, name):
        path = self.work / name
        path.mkdir()
        return path

    def repository(self, name="sdk"):
        root = self.directory(name)
        workspace._git(root, "init", "--quiet", "--initial-branch", "main")
        workspace._git(root, "config", "user.name", "Fixture")
        workspace._git(root, "config", "user.email", "fixture@example.invalid")
        (root / "producer").write_text("producer", encoding="utf-8")
        self.commit(root)
        return root

    @staticmethod
    def commit(root):
        workspace._git(root, "add", ".")
        workspace._git(root, "commit", "--quiet", "-m", "fixture")

    def rust_fixture(self, root, *, manifest=None):
        fixture = root / "fixtures/consumers/rust"
        (fixture / "src").mkdir(parents=True)
        (fixture / "src/main.rs").write_text("fn main() {}\n", encoding="utf-8")
        if manifest is not None:
            (fixture / "Cargo.toml.in").write_text(manifest, encoding="utf-8")
        (fixture / "Cargo.lock").write_text("producer state", encoding="utf-8")
        (root / "rust-toolchain.toml").write_text(
            '[toolchain]\nchannel = "1.99.1"\n', encoding="utf-8"
        )
        self.commit(root)

    def cli(self, root, argv, packages=("configuration-storage",), **options):
        return rust_c.check_installed(
            root=root,
            git_url=GIT_URL,
            rust_packages=packages,
            framework=FRAMEWORK,
            header=HEADER,
            argv=argv,
            **options,
        )

    def test_complete_bundle_delivers_exact_source_through_canonical_url(self):
        root = self.repository()
        rev, tree = workspace._source_revision(root, None)
        bundle = self.work / "sdk.bundle"
        workspace._git(root, "bundle", "create", str(bundle), "HEAD")
        task = self.directory("task")
        env = workspace._environment(task, rust=True)
        mirror = rust_git._prepare_git_delivery(bundle, task, env, GIT_URL, rev, tree)
        self.assertEqual(
            workspace._git(mirror, "rev-parse", "--is-shallow-repository", env=env), "false"
        )
        remote = self.work / "consumer-checkout"
        workspace._git(task, "clone", GIT_URL, str(remote), env=env)
        self.assertEqual(workspace._source_revision(remote, rev), (rev, tree))
        self.assertEqual(workspace._source_revision(root, rev), (rev, tree))

    def test_host_mirror_head_must_match_its_pin(self):
        root = self.repository()
        revision, tree = workspace._source_revision(root, None)
        (root / "producer").write_text("another revision", encoding="utf-8")
        self.commit(root)
        bundle = self.work / "dependency.bundle"
        workspace._git(root, "bundle", "create", str(bundle), "HEAD")

        task = self.directory("ci")
        env = workspace._environment(task, rust=True)
        with self.assertRaisesRegex(ValueError, "HEAD differs from the SDK Git pin"):
            rust_git._prepare_git_delivery(
                bundle, task, env, GIT_URL, revision, tree, require_head=True
            )
        self.assertEqual(Path(env["GIT_CONFIG_GLOBAL"]).read_bytes(), b"")

        task = self.directory("local")
        env = workspace._environment(task, rust=True)
        mirror = rust_git._prepare_git_delivery(bundle, task, env, GIT_URL, revision, tree)
        self.assertEqual(workspace._git(mirror, "rev-parse", revision + "^{tree}", env=env), tree)

    def dependency_repository(self, name="dependency"):
        source = self.repository(name)
        (source / "producer").write_text("distinct " + name, encoding="utf-8")
        self.commit(source)
        revision, _ = workspace._source_revision(source, None)
        row = {
            "url": f"https://git.example.net/team/libs/{name}",
            "revision": revision,
        }
        return source, row

    def test_additional_sdk_uses_exact_file_only_delivery(self):
        root = self.repository()
        source, row = self.dependency_repository()
        producer_cache = self.directory("producer-cache")
        source = source.rename(producer_cache / source.name)
        manifest = source / "Cargo.toml"
        manifest.touch()
        self.commit(source)
        revision = workspace._git(source, "rev-parse", "HEAD")
        workspace._git(source, "checkout", "--quiet", "--detach", revision)
        extra = git_package_identity(DEPENDENCY_URL, revision)
        (root / "Cargo.lock").write_text(
            'version = 4\n\n[[package]]\nname = "dependency"\nversion = "0.1.0"\n'
            f'source = "{extra}"\n',
            encoding="utf-8",
        )
        self.rust_fixture(root)
        producer, tree = workspace._source_revision(root, None)
        sources = {
            "configuration-storage": f"git+{GIT_URL}?rev={producer}#{producer}",
            "dependency": extra,
            "workspace-crate": extra,
            "registry-crate": "registry+https://github.com/rust-lang/crates.io-index",
        }
        config = self.work / "host.gitconfig"
        config.write_text(
            f'[url "{source.as_uri()}"]\n  insteadOf = {row["url"]}\n', encoding="utf-8"
        )
        original = rust_git._run_rust
        inspect = registry_sources.offline_command
        producer_metadata = []

        def inspect_producer(arguments, cwd, env, *, operation):
            if arguments[0] != "cargo":
                return inspect(arguments, cwd, env, operation=operation)
            self.assertEqual(cwd, root)
            self.assertEqual(env["CARGO_HOME"], str(producer_cache))
            self.assertNotIn("GH_TOKEN", env)
            self.assertIn("--locked", arguments)
            self.assertIn("--offline", arguments)
            producer_metadata.append(arguments)
            return json.dumps(
                {
                    "workspace_root": str(root),
                    "packages": [
                        {
                            "name": "dependency",
                            "version": "0.1.0",
                            "source": extra,
                            "manifest_path": str(manifest),
                        }
                    ],
                }
            ).encode()

        def cargo(command, *, cwd, env):
            if command[1] == "-vV":
                return SimpleNamespace(stdout=FIXTURE_RUSTC_REPORT)
            cache = Path(env["CARGO_HOME"])
            self.assertNotEqual(cache, producer_cache)
            if command[1] == "metadata":
                self.assertFalse(cwd.is_relative_to(root))
                self.assertEqual(list(cache.iterdir()), [])
                self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "file")
                self.assertEqual(
                    tomllib.loads((cwd / "Cargo.toml").read_text(encoding="utf-8"))["dependencies"],
                    {
                        "configuration-storage": {"git": GIT_URL, "rev": producer},
                        "dependency": {"git": DEPENDENCY_URL, "rev": revision},
                    },
                )
                for name in ("GH_TOKEN", "GIT_CONFIG_COUNT", "VM_RUNNER_SOURCE_MANIFEST"):
                    self.assertNotIn(name, env)
                for url, pin in ((GIT_URL, producer), (DEPENDENCY_URL, revision)):
                    checkout = cache / pin
                    workspace._git(cwd, "clone", url, str(checkout), env=env)
                    self.assertEqual(workspace._git(checkout, "rev-parse", "HEAD", env=env), pin)
                (cwd / "Cargo.lock").write_text(
                    "".join(
                        f'[[package]]\nname = "{name}"\nsource = "{identity}"\n'
                        for name, identity in sources.items()
                    ),
                    encoding="utf-8",
                )
                marker = cache / "Cargo.toml"
                marker.write_text("", encoding="utf-8")
                return SimpleNamespace(
                    stdout=json.dumps(
                        {
                            "packages": [
                                {"name": name, "source": identity, "manifest_path": str(marker)}
                                for name, identity in sources.items()
                            ]
                        }
                    )
                )
            return SimpleNamespace(stdout="")

        pin = {"git": DEPENDENCY_URL, "rev": revision}
        for delivery in ("controller", "explicit", "lock"):
            report = self.work / f"evidence-{delivery}.json"
            producer_metadata.clear()
            selected = dict(os.environ, CARGO_HOME=str(producer_cache), GH_TOKEN="fixture")
            selected["GIT_CONFIG_GLOBAL"] = str(config) if delivery == "controller" else os.devnull
            # A missing controller rewrite must not affect an explicit caller-provided source.
            if delivery == "lock":
                selected.pop("VM_RUNNER_SOURCE_MANIFEST", None)
            else:
                selected["VM_RUNNER_SOURCE_MANIFEST"] = str(self.work / "manifest.json")
            with (
                self.subTest(delivery=delivery),
                patch.object(
                    rust_git,
                    "_run_rust",
                    side_effect=lambda *args, **kw: original(*args, runner=cargo, **kw),
                ),
                patch.object(shutil, "which", return_value="prepared-cargo"),
                patch.object(registry_sources, "offline_command", side_effect=inspect_producer),
                patch.dict(os.environ, selected, clear=True),
            ):
                argv = [
                    "--language",
                    "rust",
                    "--evidence",
                    str(report),
                    "--git-dependencies-from-lock",
                ]
                if delivery == "explicit":
                    argv += ["--git-dependency-source", f"{DEPENDENCY_URL}={source}"]
                self.cli(root, argv, rust_git_dependencies={"dependency": pin})
                self.assertEqual(len(producer_metadata), int(delivery == "lock"))
                evidence = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(evidence["state"], "passed")
                self.assertEqual(evidence["rust"]["mirrorTree"], tree)
                self.assertEqual(evidence["rust"]["gitIdentity"], sources["configuration-storage"])
                self.assertEqual(evidence["rust"]["gitDependencies"], {"dependency": extra})

        with (
            patch.dict(
                os.environ,
                GIT_CONFIG_GLOBAL=os.devnull,
                VM_RUNNER_SOURCE_MANIFEST=str(self.work / "manifest.json"),
            ),
            patch.object(rust_git, "locked_git_checkouts") as fallback,
            self.assertRaisesRegex(
                ValueError, "Supply a local Git mirror|Expected one exact local Git mirror"
            ),
        ):
            self.cli(
                root,
                ["--language", "rust", "--git-dependencies-from-lock"],
                rust_git_dependencies={"dependency": pin},
            )
        fallback.assert_not_called()

    def test_only_imports_one_exact_file_rewrite_from_the_selected_git_config(self):
        env = workspace._environment(self.directory("client"), rust=True)
        mirror = self.directory("local mirror % # with spaces")
        entry = f'[url "{mirror.as_uri()}"]\n  insteadOf = {DEPENDENCY_URL}\n'
        config = self.work / "host.gitconfig"
        other = self.work / "extra.gitconfig"
        other.write_text(entry, encoding="utf-8")
        with patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config)):
            config.write_text(entry + "[include]\n  path = extra.gitconfig\n", encoding="utf-8")
            self.assertEqual(rust_git._host_mirror(DEPENDENCY_URL, self.work, env), mirror)
            config.write_text(entry.replace("%23", "#").replace("%20", " "), encoding="utf-8")
            self.assertEqual(rust_git._host_mirror(DEPENDENCY_URL, self.work, env), mirror)
            for ignored in (
                entry + entry,
                entry.replace(DEPENDENCY_URL, DEPENDENCY_URL[:-4]),
                entry.replace(mirror.as_uri(), "https://example.org/dep.git"),
                entry.replace(mirror.as_uri(), "file://storage.example.org/dep.git"),
                "[include]\n  path = extra.gitconfig\n",
            ):
                with self.subTest(ignored=ignored):
                    config.write_text(ignored, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "one exact local Git mirror"):
                        rust_git._host_mirror(DEPENDENCY_URL, self.work, env)

    def test_multiple_private_repositories_and_workspace_crates_use_exact_git_identities(self):
        root = self.repository()
        first, first_row = self.dependency_repository()
        second, second_row = self.dependency_repository("layout")
        origins = (first_row, second_row)
        dependencies = {
            name: {"git": row["url"], "rev": row["revision"]}
            for name, row in (
                ("dependency", first_row),
                ("layout", second_row),
                ("layout-native", second_row),
            )
        }
        self.rust_fixture(root)
        revision, _ = workspace._source_revision(root, None)
        identities = {
            name: git_package_identity(pin["git"], pin["rev"]) for name, pin in dependencies.items()
        }
        identities["configuration-storage"] = git_package_identity(GIT_URL, revision)
        config = self.work / "host.gitconfig"
        config.write_text(
            "".join(
                f'[url "{repo.as_uri()}"]\n  insteadOf = {row["url"]}\n'
                for repo, row in ((first, first_row), (second, second_row))
            ),
            encoding="utf-8",
        )
        calls = []

        def cargo(command, *, cwd, env):
            if command[1] == "-vV":
                return SimpleNamespace(stdout=FIXTURE_RUSTC_REPORT)
            calls.append(command[1])
            marker = Path(env["CARGO_HOME"]) / "Cargo.toml"
            if command[1] == "metadata":
                self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "file")
                config = Path(env["GIT_CONFIG_GLOBAL"]).read_text(encoding="utf-8")
                self.assertEqual(config.count("insteadOf = "), 3)
                for url, commit in [
                    (GIT_URL, revision),
                    *((row["url"], row["revision"]) for row in origins),
                ]:
                    target = marker.parent / commit
                    workspace._git(cwd, "clone", url, target, env=env)
                    self.assertEqual(workspace._git(target, "rev-parse", "HEAD", env=env), commit)
                (cwd / "Cargo.lock").write_text(
                    "".join(
                        f'[[package]]\nname = "{name}"\nsource = "{source}"\n'
                        for name, source in identities.items()
                    ),
                    encoding="utf-8",
                )
                marker.touch()
                return SimpleNamespace(
                    stdout=json.dumps(
                        {
                            "packages": [
                                {"name": name, "source": source, "manifest_path": str(marker)}
                                for name, source in identities.items()
                            ],
                        }
                    )
                )
            return SimpleNamespace(stdout="")

        original = rust_git._run_rust
        explicit = [
            "--git-dependency-source",
            f"{second_row['url']}={second}",
            "--git-dependency-source",
            f"{first_row['url']}={first}",
        ]
        with (
            patch.object(
                rust_git,
                "_run_rust",
                side_effect=lambda *args, **kw: original(*args, runner=cargo, **kw),
            ),
            patch.object(shutil, "which", return_value="prepared-cargo"),
        ):
            for host_mirrors in (True, False):
                evidence = self.work / f"multiple-{host_mirrors}.json"
                with (
                    self.subTest(host_mirrors=host_mirrors),
                    patch.dict(
                        os.environ, {"GIT_CONFIG_GLOBAL": str(config) if host_mirrors else ""}
                    ),
                ):
                    self.cli(
                        root,
                        [
                            "--language",
                            "rust",
                            "--evidence",
                            str(evidence),
                            *([] if host_mirrors else explicit),
                        ],
                        rust_git_dependencies=dependencies,
                    )
                    self.assertEqual(calls, ["metadata", "run"])
                    calls.clear()
                    summary = json.loads(evidence.read_text(encoding="utf-8"))
                    self.assertEqual(summary["state"], "passed")
                    self.assertEqual(
                        summary["rust"]["gitDependencies"],
                        {name: identities[name] for name in dependencies},
                    )

            (second / "producer").write_text("newer than the advertised pin", encoding="utf-8")
            self.commit(second)
            with (
                patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config)),
                self.assertRaisesRegex(ValueError, "mirror HEAD differs"),
            ):
                self.cli(root, ["--language", "rust"], rust_git_dependencies=dependencies)
            self.assertEqual(calls, [])

            with self.assertRaisesRegex(ValueError, "requires a distinct delivery"):
                self.cli(
                    root,
                    [
                        "--language",
                        "rust",
                        *explicit[:1],
                        f"{second_row['url']}={first}",
                        *explicit[2:],
                    ],
                    rust_git_dependencies=dependencies,
                )
            self.assertEqual(calls, [])

    def test_each_local_source_needs_its_full_https_url_even_for_one_repository(self):
        a, b = GIT_URL, DEPENDENCY_URL
        pins = dict.fromkeys((a, b))
        path = "file with an=equals sign"
        for unqualified in (path, f"org/fixture={path}"):
            with self.assertRaisesRegex(ValueError, "HTTPS_URL=PATH"):
                rust_git._local_dependency_sources([unqualified], {a: None})
        self.assertEqual(
            rust_git._local_dependency_sources([f"{a}={path}"], {a: None}), {a: Path(path)}
        )
        for values in (
            [path],
            [f"{a}={path}"],
            [f"{a}=one", f"{a}=two"],
            [f"{a}=one", "naviapps/other=two"],
            [f"{a}=one", f"{b}="],
        ):
            with (
                self.subTest(values=values),
                self.assertRaisesRegex(ValueError, "each SDK Git source once"),
            ):
                rust_git._local_dependency_sources(values, pins)

    def test_git_urls_are_exact_and_safe_for_both_the_sdk_and_dependencies(self):
        first = {"git": DEPENDENCY_URL, "rev": "a" * 40}
        with self.assertRaisesRegex(ValueError, "one exact revision"):
            rust_git._extra_dependencies(
                {"first": first, "second": first | {"rev": "b" * 40}}, GIT_URL, ()
            )
        for url in (
            "http://git.example.net/project",
            "https://user:pass@git.example.net/project",
            "https://git.example.net/project?rev=main",
            "https://git.example.net/project#main",
            "https://Git.Example.Net/project",
            "https://git.example.net:443/project",
            "https://git.example.net:65536/project",
            "https://git.example.net/a/../project",
            "https://git.example.net//project",
            "https://git.example.net/project/.git/config",
            "https://git.example.net/project%2fother",
            "https://git.example.net/project\n",
        ):
            with self.subTest(url=url):
                with self.assertRaisesRegex(ValueError, "HTTPS Git URL"):
                    rust_git._extra_dependencies(None, url, ())
                with self.assertRaisesRegex(ValueError, "HTTPS Git URL"):
                    rust_git._extra_dependencies({"dependency": first | {"git": url}}, GIT_URL, ())

    def test_shallow_source_cannot_replace_complete_delivery(self):
        root = self.repository()
        rev, tree = workspace._source_revision(root, None)
        shallow = self.work / "shallow"
        workspace._git(self.work, "clone", "--depth=1", root.as_uri(), str(shallow))
        task = self.directory("task")
        with self.assertRaisesRegex(ValueError, "complete local mirror or bundle"):
            rust_git._prepare_git_delivery(
                shallow, task, workspace._environment(task, rust=True), GIT_URL, rev, tree
            )
        self.assertFalse((task / "sdk.git").exists())

    def test_default_manifest_uses_only_the_verified_git_dependency_inputs(self):
        fixture = self.directory("consumer")
        packages = ("preset-documents", "preset-documents-file-io")
        revision = "a" * 40
        records = rust_git._dependency_records(packages, git_package_identity(GIT_URL, revision))

        manifest = tomllib.loads(rust_git._rust_manifest(fixture, type(self).verifier, records))

        self.assertEqual(
            manifest["package"],
            {"name": "sdk-rust-consumer", "version": "0.0.0", "edition": "2024", "publish": False},
        )
        self.assertEqual(manifest["workspace"], {})
        self.assertEqual(
            manifest["dependencies"], {name: {"git": GIT_URL, "rev": revision} for name in packages}
        )
        self.assertEqual(list(fixture.iterdir()), [])

    def test_manifest_preserves_fixture_features_and_renders_exact_optional_and_registry_pins(self):
        fixture = self.directory("consumer")
        template = fixture / "Cargo.toml.in"
        template.write_text(
            '[package]\nname = "outside-client"\nversion = "0.1.0"\nedition = "2024"\n'
            'default-run = "selected"\n[workspace]\nresolver = "3"\n'
            '[features]\ngeometry = ["dep:rendering"]\n'
            '[[bin]]\nname = "selected"\npath = "src/selected.rs"\n',
            encoding="utf-8",
        )
        packages = ("recognition", "rendering")
        revision = "a" * 40
        dependency = "b" * 40
        registry = {"tokio": {"version": "=1.54.1", "features": ["macros", "rt"]}}
        records = rust_git._dependency_records(
            packages,
            git_package_identity(GIT_URL, revision),
            dependencies={"dependency": git_package_identity(DEPENDENCY_URL, dependency)},
            optional=("rendering",),
            registry=registry,
        )

        manifest = tomllib.loads(
            rust_git._rust_manifest(fixture, type(self).verifier, records, registry=registry)
        )

        self.assertEqual(manifest["package"]["default-run"], "selected")
        self.assertEqual(manifest["workspace"], {"resolver": "3"})
        self.assertEqual(manifest["features"], {"geometry": ["dep:rendering"]})
        self.assertEqual(manifest["bin"], [{"name": "selected", "path": "src/selected.rs"}])
        self.assertEqual(
            manifest["dependencies"],
            {
                "recognition": {"git": GIT_URL, "rev": revision},
                "rendering": {"git": GIT_URL, "rev": revision, "optional": True},
                "dependency": {"git": DEPENDENCY_URL, "rev": dependency},
                "tokio": registry["tokio"],
            },
        )

    def test_fixture_manifest_must_not_supply_dependencies_or_redirect_the_workspace(self):
        fixture = self.directory("consumer")
        template = fixture / "Cargo.toml.in"
        package = '[package]\nname = "outside-client"\nversion = "0.0.0"\nedition = "2024"\n'
        workspace = "[workspace]\n"
        verifier = Mock(side_effect=AssertionError("A redirected fixture reached generation"))
        records = rust_git._dependency_records(
            ("producer",), git_package_identity(GIT_URL, "a" * 40)
        )
        for invalid in (
            package,
            package + 'workspace = "../developer"\n' + workspace,
            package + workspace + 'members = ["../developer"]\n',
            package + workspace + '[dependencies]\nproducer = { path = "../developer" }\n',
            package + workspace + "[dev-dependencies]\n",
            package + workspace + "[build-dependencies]\n",
            package + workspace + "[target.'cfg(unix)'.dependencies]\n",
            package + workspace + "[workspace.dependencies]\n",
            package + workspace + "[patch.crates-io]\n",
            package + workspace + "[replace]\n",
        ):
            with self.subTest(manifest=invalid):
                template.write_text(invalid, encoding="utf-8")
                with self.assertRaises(ValueError):
                    rust_git._rust_manifest(fixture, verifier, records)

    def test_rust_metadata_rejects_a_manifest_outside_the_client_and_fresh_cache(self):
        client, cache = self.directory("client"), self.directory("cargo-home")
        package = "configuration-storage"
        expected = f"git+{GIT_URL}?rev={'a' * 40}#{'a' * 40}"
        manifest = cache / "Cargo.toml"
        manifest.write_text("resolved", encoding="utf-8")

        def verify(path):
            rust_git._verify_packages(
                type(self).verifier,
                [{"name": package, "source": expected, "manifest_path": str(path)}],
                (package,),
                expected,
                roots=(client, cache),
            )

        verify(manifest)
        outside = self.directory("cargo-home-sibling") / "Cargo.toml"
        outside.write_text("developer", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "escaped"):
            verify(outside)
        with self.assertRaisesRegex(ValueError, "absolute"):
            verify("Cargo.toml")

    @unittest.skipIf(os.name == "nt", "Windows symlink creation requires additional privileges")
    def test_rust_metadata_resolves_symlinks_before_checking_the_manifest_boundary(self):
        client, cache = self.directory("client"), self.directory("cargo-home")
        package = "configuration-storage"
        expected = f"git+{GIT_URL}?rev={'a' * 40}#{'a' * 40}"
        alias = cache / "Cargo.toml"
        inside, outside = client / "Cargo.toml", self.work / "developer-Cargo.toml"
        inside.touch()
        outside.touch()

        def verify():
            rust_git._verify_packages(
                type(self).verifier,
                [{"name": package, "source": expected, "manifest_path": str(alias)}],
                (package,),
                expected,
                roots=(client, cache),
            )

        alias.symlink_to(inside)
        verify()
        alias.unlink()
        alias.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "escaped"):
            verify()
        alias.unlink()
        cache.rmdir()
        cache.symlink_to(client, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "ordinary client and cache roots"):
            verify()

    def test_identity_verifier_rejects_ambiguous_framing_before_launching(self):
        with (
            patch.object(subprocess, "run") as launch,
            self.assertRaisesRegex(ValueError, "Invalid Cargo package evidence record"),
        ):
            rust_git._verify_packages(
                type(self).verifier, [{"name": "bad\0record"}], ("producer",), GIT_URL
            )
        launch.assert_not_called()

    def test_identity_verifier_reports_transport_failures_without_process_output(self):
        for result, exception, message in (
            (None, subprocess.TimeoutExpired("fixture", 120), "Cannot run"),
            (None, OSError("private process error"), "Cannot run"),
            (
                subprocess.CompletedProcess([], 1, b"", b"private process error"),
                None,
                "Unexpected response",
            ),
            (
                subprocess.CompletedProcess([], 0, b"private process output", b""),
                None,
                "Unexpected response",
            ),
        ):
            with (
                self.subTest(message=message, result=result),
                patch.object(subprocess, "run", return_value=result, side_effect=exception),
                self.assertRaisesRegex(ValueError, message) as failure,
            ):
                rust_git._verify_packages(type(self).verifier, [{"name": "producer"}], (), GIT_URL)
            self.assertNotIn("private", str(failure.exception))

    def test_fixture_selection_rejects_empty_or_invalid_transport_output(self):
        for output in (b"", b"bad\0field", b"\xff"):
            with (
                self.subTest(output=output),
                patch.object(
                    subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0, output, b""),
                ),
                self.assertRaisesRegex(ValueError, "Unexpected response"),
            ):
                type(self).verifier("select-executable", [], selects=True)

    def test_windows_fixture_executable_stays_inside_its_selected_target(self):
        target = windows.MSVC_TARGETS["x64"]
        target_directory = self.directory("fresh files")
        executable = target_directory / target / "debug" / "検証.EXE"
        outside = target_directory / windows.MSVC_TARGETS["arm64"] / "debug" / "fixture.exe"
        wrong_extension = executable.with_suffix(".txt")
        for path in (executable, outside, wrong_extension):
            write_pe(path, windows.MSVC_MACHINES["x64"])

        def select(path):
            return type(self).verifier(
                "select-executable",
                [str(target_directory), target, "id", "fixture", "id", "fixture", "bin", str(path)],
                selects=True,
            )

        self.assertEqual(select(executable), str(executable))
        for path in (outside, executable.parent, wrong_extension, "検証.EXE"):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(ValueError, "inside the fresh target directory"),
            ):
                select(path)

        valid = executable.read_bytes()
        for image in (
            valid[:63],
            b"NZ" + valid[2:],
            valid[:60] + b"\x3f" + valid[61:],
            valid[:60] + b"\xff" * 4 + valid[64:],
            valid[:69],
            valid[:64] + b"PX" + valid[66:],
        ):
            with (
                self.subTest(image=image),
                self.assertRaisesRegex(ValueError, r"Cannot read Windows PE image .*検証\.EXE"),
            ):
                executable.write_bytes(image)
                select(executable)
        write_pe(executable, windows.MSVC_MACHINES["arm64"])
        with self.assertRaisesRegex(ValueError, "Expected target-native x64 PE image"):
            select(executable)

    def test_windows_fixture_executable_rejects_a_redirected_target_root(self):
        target = windows.MSVC_TARGETS["x64"]
        target_directory = self.directory("target")
        external = self.directory("other") / target
        write_pe(external / "fixture.exe", windows.MSVC_MACHINES["x64"])
        linked = target_directory / target
        symlink_or_skip(self, linked, external, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "inside the fresh target directory"):
            type(self).verifier(
                "select-executable",
                [
                    str(target_directory),
                    target,
                    "id",
                    "fixture",
                    "id",
                    "fixture",
                    "bin",
                    str(linked / "fixture.exe"),
                ],
                selects=True,
            )

    def test_rust_modes_reuse_one_git_install_and_keep_selected_metadata(self):
        root = self.repository()
        packages = ("recognition", "rendering")
        self.rust_fixture(
            root,
            manifest=(
                '[package]\nname = "feature-client"\nversion = "0.0.0"\nedition = "2024"\n'
                '[workspace]\n[features]\ngeometry = ["dep:rendering"]\nraster = ["geometry"]\n'
            ),
        )
        revision, _ = workspace._source_revision(root, None)
        identity = git_package_identity(GIT_URL, revision)
        lock = "".join(
            f'[[package]]\nname = "{name}"\nsource = "{identity}"\n' for name in packages
        ).encode()
        modes = {
            "recognition": rust_git.ConsumerMode((), packages[:1]),
            "geometry": rust_git.ConsumerMode(
                ("geometry",), packages, excluded_features=(("rendering", "raster"),)
            ),
            "raster": rust_git.ConsumerMode(
                ("raster",),
                packages,
                required_packages=("paint",),
                required_features=(("rendering", "raster"),),
            ),
        }
        report = self.work / "features.json"
        actions, caches = [], set()
        geometry_issue = None
        verifier = Mock(wraps=type(self).verifier)
        self.prepare_verifier.return_value = verifier
        original = rust_git._run_rust

        def edge(name, kind=None):
            return {"pkg": name, "dep_kinds": [{"kind": kind}]}

        def fake_cargo(command, *, cwd, env):
            action = command[1]
            actions.append(action)
            if action == "-vV":
                self.assertNotIn("CARGO_HOME", env)
                return SimpleNamespace(stdout=FIXTURE_RUSTC_REPORT)
            cache = Path(env["CARGO_HOME"])
            caches.add(cache)
            if action == "fetch":
                self.assertFalse((cwd / "Cargo.lock").exists())
                self.assertNotIn("--locked", command)
                manifest = tomllib.loads((cwd / "Cargo.toml").read_text(encoding="utf-8"))
                self.assertEqual(
                    manifest["features"], {"geometry": ["dep:rendering"], "raster": ["geometry"]}
                )
                self.assertEqual(
                    manifest["dependencies"],
                    {
                        "recognition": {"git": GIT_URL, "rev": revision},
                        "rendering": {"git": GIT_URL, "rev": revision, "optional": True},
                    },
                )
                (cwd / "Cargo.lock").write_bytes(lock)
            if action in {"metadata", "run"}:
                self.assertIn("--locked", command)
                self.assertIn("--offline", command)
                self.assertIn("--no-default-features", command)
                mode = (
                    command[command.index("--features") + 1]
                    if "--features" in command
                    else "recognition"
                )
                if action == "run":
                    self.assertEqual(Path(command[-1]).name, mode)
                    self.assertTrue(report.with_suffix(f".{mode}.cargo-metadata.json").exists())
                    return SimpleNamespace(stdout=mode + " passed\n")
                self.assertIn("--filter-platform", command)
                active = modes[mode].packages
                raster = mode == "raster" or (mode == "geometry" and geometry_issue is not None)
                entries = [
                    {"id": "client", "name": "client", "manifest_path": str(cwd / "Cargo.toml")}
                ]
                nodes = [{"id": "client", "features": [], "deps": [edge(name) for name in active]}]
                for name in (*active, "paint"):
                    manifest = cache / name / "Cargo.toml"
                    manifest.parent.mkdir(exist_ok=True)
                    manifest.touch()
                    source = identity if name in packages else rust_git.PUBLIC_REGISTRY
                    if mode == "geometry" and geometry_issue == "identity" and name == "rendering":
                        source = "wrong-source"
                    entries.append(
                        {
                            "id": name,
                            "name": name,
                            "source": source,
                            "manifest_path": str(manifest),
                        }
                    )
                    draws = name == "rendering" and raster
                    nodes.append(
                        {
                            "id": name,
                            "features": ["raster"] if draws else [],
                            "deps": [edge("paint", None if draws else "dev")]
                            if name == "rendering"
                            else [],
                        }
                    )
                if mode == "geometry" and geometry_issue == "malformed-graph":
                    del nodes[0]["features"]
                return SimpleNamespace(
                    stdout=json.dumps(
                        {"packages": entries, "resolve": {"root": "client", "nodes": nodes}}
                    )
                )
            return SimpleNamespace(stdout="")

        def rust(*args, **kwargs):
            return original(*args, runner=fake_cargo, **kwargs)

        def check():
            with (
                patch.object(rust_git, "_run_rust", side_effect=rust),
                patch.object(shutil, "which", return_value="prepared-cargo"),
            ):
                rust_c.check_installed(
                    root=root,
                    git_url=GIT_URL,
                    rust_packages=packages,
                    rust_modes=modes,
                    argv=["--evidence", str(report)],
                )

        check()
        self.assertEqual(
            [call.args[0] for call in verifier.call_args_list],
            ["fixture-dependencies", "Cargo.lock", *(["Cargo metadata mode"] * len(modes))],
        )
        self.assertEqual(actions.count("fetch"), 1)
        self.assertEqual(len(caches), 1)
        self.assertTrue(not any(cache.exists() for cache in caches))
        evidence = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(evidence["state"], "passed")
        self.assertEqual(report.with_suffix(".Cargo.lock").read_bytes(), lock)
        for mode, normal in {
            "recognition": ["recognition"],
            "geometry": ["recognition", "rendering"],
            "raster": ["paint", "recognition", "rendering"],
        }.items():
            result = evidence["rust"]["modes"][mode]
            self.assertEqual(result["state"], "passed")
            self.assertEqual(result["checks"], {"normalDependencies": normal})
            self.assertEqual(result["runtimeOutput"], mode + " passed\n")

        for geometry_issue, diagnostic, admitted in (
            ("feature", "raster", True),
            ("malformed-graph", "Invalid Cargo normal graph record", True),
            ("identity", "must retain the exact public SDK Git identities", False),
        ):
            report = self.work / f"rejected-{geometry_issue}.json"
            actions.clear()
            with self.subTest(issue=geometry_issue), self.assertRaisesRegex(ValueError, diagnostic):
                check()
            self.assertEqual(actions.count("run"), 1)
            self.assertEqual(
                report.with_suffix(".geometry.cargo-metadata.json").is_file(), admitted
            )
            self.assertFalse(report.with_suffix(".raster.cargo-metadata.json").exists())
            failure = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(failure["state"], "failed")
            mode_evidence = failure["rust"]["modes"]
            self.assertEqual(mode_evidence["recognition"]["state"], "passed")
            self.assertEqual(mode_evidence["recognition"]["runtimeOutput"], "recognition passed\n")
            self.assertNotIn("raster", mode_evidence)
            if admitted:
                self.assertEqual(mode_evidence["geometry"]["state"], "resolved")
                self.assertNotIn("checks", mode_evidence["geometry"])
                self.assertNotIn("runtimeOutput", mode_evidence["geometry"])
            else:
                self.assertNotIn("geometry", mode_evidence)

    def test_rust_uses_fresh_cache_and_keeps_own_resolution_when_run_fails(self):
        root = self.repository()
        packages = ("preset-documents", "preset-documents-file-io")
        self.rust_fixture(root)
        rev, tree = workspace._source_revision(root, None)
        identity = f"git+{GIT_URL}?rev={rev}#{rev}"
        lock = "".join(
            f'[[package]]\nname = "{name}"\nsource = "{identity}"\n' for name in packages
        ).encode()
        report = self.work / "evidence.json"
        events = []
        work_dirs = []
        original = rust_git._run_rust

        def fake_cargo(command, *, cwd, env):
            action = command[1]
            events.append(action)
            if action == "-vV":
                self.prepare_verifier.assert_not_called()
                self.assertNotIn("CARGO_HOME", env)
                self.assertNotIn("RUSTUP_AUTO_INSTALL", env)
                return SimpleNamespace(stdout=FIXTURE_RUSTC_REPORT)
            if action == "metadata":
                self.assertEqual(command[2:], ["--format-version", "1"])
                self.prepare_verifier.assert_called_once()
                self.assertNotIn("CARGO_HOME", self.prepare_verifier.call_args.args[2])
                self.assertNotIn("CARGO_TARGET_DIR", self.prepare_verifier.call_args.args[2])
                self.assertNotIn("RUSTUP_AUTO_INSTALL", self.prepare_verifier.call_args.args[2])
                self.assertNotIn("RUSTUP_AUTO_INSTALL", env)
                work_dirs.append(cwd.parent.parent)
                self.assertFalse((cwd / "Cargo.lock").exists())
                self.assertEqual(list(Path(env["CARGO_HOME"]).iterdir()), [])
                self.assertEqual(Path(env["CARGO_TARGET_DIR"]), cwd.parent / "target")
                self.assertEqual(env["RUSTUP_TOOLCHAIN"], "1.99.1")
                self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "file")
                for key in ("RUSTFLAGS", "GITHUB_TOKEN", "VM_RUNNER_SOURCE_MANIFEST"):
                    self.assertNotIn(key, env)
                (cwd / "Cargo.lock").write_bytes(lock)
                selected = []
                for name in packages:
                    manifest = Path(env["CARGO_HOME"]) / "git/checkouts/sdk" / name / "Cargo.toml"
                    manifest.parent.mkdir(parents=True)
                    manifest.write_text("dependency", encoding="utf-8")
                    selected.append(
                        {"name": name, "source": identity, "manifest_path": str(manifest)}
                    )
                return SimpleNamespace(stdout=json.dumps({"packages": selected}))
            if action == "run":
                self.assertEqual(command[2:5], ["--locked", "--offline", "--"])
                self.assertEqual(list(Path(command[-1]).iterdir()), [])
                self.assertEqual(report.with_suffix(".Cargo.lock").read_bytes(), lock)
                self.assertTrue(report.with_suffix(".cargo-metadata.json").exists())
                raise subprocess.CalledProcessError(1, command)
            return SimpleNamespace(stdout="")

        def rust(*args):
            return original(*args, runner=fake_cargo)

        with (
            patch.object(rust_git, "_run_rust", side_effect=rust),
            patch.object(shutil, "which", return_value="prepared-cargo"),
            patch.dict(os.environ, {"CARGO_HOME": "producer", "RUSTFLAGS": "producer"}),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            self.cli(root, ["--language", "rust", "--evidence", str(report)], packages)
        evidence = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(evidence["sdkTree"], tree)
        self.assertEqual(evidence["state"], "failed")
        self.assertEqual(evidence["rust"]["gitIdentity"], identity)
        self.assertEqual(evidence["rust"]["cargoLockSHA256"], hashlib.sha256(lock).hexdigest())
        self.assertEqual(events, ["-vV", "metadata", "run"])
        self.assertTrue(work_dirs and not any(path.exists() for path in work_dirs))

    @unittest.skipIf(os.name == "nt", "Requires POSIX symlinks")
    def test_evidence_refuses_report_and_selected_rust_sidecar_symlinks_before_work(self):
        root = self.repository()
        sentinel = root / "producer"
        original = sentinel.read_bytes()
        revision = workspace._source_revision(root, None)
        for index, suffix in enumerate(
            (None, ".Cargo.lock", ".cargo-metadata.json", ".geometry.cargo-metadata.json")
        ):
            report = self.work / f"evidence-{index}.json"
            output = report.with_suffix(suffix) if suffix else report
            output.symlink_to(sentinel)
            modes = (
                {
                    "rust_modes": {
                        "geometry": rust_git.ConsumerMode(("geometry",), ("configuration-storage",))
                    },
                }
                if suffix == ".geometry.cargo-metadata.json"
                else {}
            )
            with (
                self.subTest(suffix=suffix),
                patch.object(rust_git, "_run_rust") as rust,
                self.assertRaisesRegex(ValueError, "evidence output already exists"),
            ):
                self.cli(root, ["--language", "rust", "--evidence", str(report)], **modes)
            rust.assert_not_called()
            self.assertTrue(output.is_symlink())
            self.assertEqual(sentinel.read_bytes(), original)
        self.assertEqual(workspace._source_revision(root, None), revision)

    @unittest.skipIf(os.name == "nt", "Requires POSIX symlinks")
    def test_new_sidecar_symlink_cannot_overwrite_producer_and_partial_evidence_survives(self):
        root = self.repository()
        sentinel = root / "producer"
        original = sentinel.read_bytes()
        revision = workspace._source_revision(root, None)
        report = self.work / "evidence.json"
        lock = b"# resolved lock\n"

        def run_rust(root, work, git_url, packages, revision, tree, delivery, resolved):
            report.with_suffix(".cargo-metadata.json").symlink_to(sentinel)
            resolved(tree, git_package_identity(git_url, revision), lock, {"packages": []})
            self.fail("A newly occupied sidecar must stop acceptance")

        with patch.object(rust_git, "_run_rust", run_rust), self.assertRaises(FileExistsError):
            self.cli(root, ["--language", "rust", "--evidence", str(report)])
        self.assertEqual(sentinel.read_bytes(), original)
        self.assertEqual(workspace._source_revision(root, None), revision)
        self.assertEqual(report.with_suffix(".Cargo.lock").read_bytes(), lock)
        self.assertEqual(json.loads(report.read_bytes())["state"], "failed")

    def test_git_replace_cannot_relabel_a_different_producer_tree(self):
        root = self.repository()
        revision, tree = workspace._source_revision(root, None)
        (root / "producer").write_text("replacement", encoding="utf-8")
        self.commit(root)
        replacement = workspace._git(root, "rev-parse", "HEAD")
        workspace._git(root, "checkout", "--quiet", "--detach", revision)
        workspace._git(root, "replace", revision, replacement)
        self.assertEqual(workspace._source_revision(root, revision), (revision, tree))
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        subprocess.run(["git", "reset", "--quiet", "--hard", "HEAD"], cwd=root, env=env, check=True)
        with self.assertRaisesRegex(ValueError, "clean committed SDK"):
            workspace._source_revision(root, revision)

    def test_dirty_producer_or_wrong_revision_stops_before_delivery(self):
        root = self.repository()
        with self.assertRaisesRegex(ValueError, "source HEAD"):
            self.cli(root, ["--language", "rust", "--revision", "a" * 40])
        (root / "untracked").write_text("dirty", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "clean committed SDK"):
            self.cli(root, ["--language", "rust"])

    def test_producer_requires_a_commit_before_delivery(self):
        root = self.directory("unborn")
        workspace._git(root, "init", "--quiet", "--initial-branch", "main")
        with self.assertRaisesRegex(ValueError, "clean committed SDK"):
            workspace._source_revision(root, None)

    def c_sdk(self, root=None, *, minimum_macos="26.0", c_receipt=C_RECEIPT):
        root = root or self.directory("c-sdk")
        (root / ".gitignore").write_text("/Artifacts/\n/.native-build/\n", encoding="utf-8")
        (root / "sdk-tooling.toml").write_text("[native]\n", encoding="utf-8")
        framework = root / FRAMEWORK
        for name, value in {
            "CFixture": b"accepted native bytes",
            "Headers/fixture.h": b"public header",
            "Resources/Info.plist": plistlib.dumps({"MinimumOSVersion": minimum_macos}),
            "Resources/ThirdPartyNotices.txt": b"original upstream notice",
        }.items():
            path = framework / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value)
        notice = root / "ThirdParty/upstream/NOTICE"
        notice.parent.mkdir(parents=True)
        notice.write_bytes(b"original upstream notice")
        fixture = root / "fixtures/consumers/c/main.c"
        fixture.parent.mkdir(parents=True)
        fixture.write_text("installed client", encoding="utf-8")
        self.receipt(root, minimum_macos=minimum_macos, c_receipt=c_receipt)
        return root

    @staticmethod
    def receipt(root, *, minimum_macos="26.0", c_receipt=C_RECEIPT):
        receipt = {
            "configuration": {"minimumMacOS": minimum_macos},
            "inputs": hashes(files(root / "ThirdParty"), root),
            "buildScriptInputDirectories": [],
            "outputs": hashes(files(root / FRAMEWORK), root),
            "toolInputs": INSPECTOR_INPUTS,
        }
        (root / c_receipt).write_text(json.dumps(receipt), encoding="utf-8")

    @staticmethod
    def verify_c_receipt(record, *, capture_outputs, **_):
        if capture_outputs() != record["outputs"]:
            raise ValueError("Native artifact differs from its receipt")

    def c_product(self, root, c_receipt=C_RECEIPT, *, minimum_macos="26.0"):
        product = SimpleNamespace(
            artifact=root / FRAMEWORK.parent.parent,
            framework_member=FRAMEWORK.relative_to(FRAMEWORK.parent.parent),
            minimum_macos=minimum_macos,
            receipt=root / c_receipt,
            _verify_receipt=Mock(side_effect=self.verify_c_receipt),
            _input_snapshot=Mock(
                side_effect=lambda *, receipt, **_: (hashes(files(root / "ThirdParty"), root), [])
            ),
        )
        self.enterContext(
            patch.object(c_framework, "xcframeworks", return_value={"fixture": product})
        )
        prepare = self.enterContext(patch.object(c_framework, "prepare_generated"))
        return product, prepare

    def stage_c(self, root, name):
        self.c_product(root)
        return c_framework._stage_generated_c(
            root, self.directory(name), FRAMEWORK, root / C_RECEIPT, Mock()
        )[:3]

    @staticmethod
    def depfile(client, *headers):
        targets = [
            header.as_posix().replace(" ", "\\ ").replace("#", "\\#").replace("$", "$$")
            for header in headers
        ]
        (client / "headers.d").write_text(
            "sdk-consumer: main.c \\\n  " + " \\\n  ".join(targets) + "\n", encoding="utf-8"
        )

    def test_c_compiles_with_only_installed_header_and_runs_in_owned_directory(self):
        root = self.c_sdk(self.repository())
        self.c_product(root)
        self.commit(root)
        task = self.directory("consumer's work #1 $HOME")
        calls = []
        hashed_binaries = []

        file_digest = hashlib.file_digest

        def inventory(stream, digest):
            path = Path(stream.name)
            if path.name == FRAMEWORK.stem:
                hashed_binaries.append(path)
            return file_digest(stream, digest)

        def fake_clang(command, *, cwd, env):
            calls.append(command)
            self.assertEqual(cwd, task / "client")
            self.assertEqual(env["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")
            for key in ("GITHUB_TOKEN", "DYLD_LIBRARY_PATH", "CPATH", "RUSTFLAGS", "CARGO_HOME"):
                self.assertNotIn(key, env)
            if "clang" in command:
                self.depfile(cwd, task / "install" / FRAMEWORK.name / "Headers" / HEADER)
                self.assertEqual(command[command.index("-MT") + 1], "sdk-consumer")
                self.assertNotIn("-I", command)
                self.assertEqual(command[command.index("-F") + 1], str(task / "install"))
                self.assertFalse(any(str(root) in argument for argument in command))
            else:
                self.assertEqual(list(Path(command[1]).iterdir()), [])
            return SimpleNamespace(stdout="fixture passed")

        with (
            patch.dict(
                os.environ, {"GITHUB_TOKEN": "fixture", "CPATH": str(root), "RUSTFLAGS": "fixture"}
            ),
            patch.object(hashlib, "file_digest", side_effect=inventory),
        ):
            evidence = c_framework._run_c(root, task, FRAMEWORK, HEADER, None, fake_clang)
        self.assertEqual(len(calls), 2)
        self.assertEqual(hashed_binaries, [task / "install" / FRAMEWORK.name / FRAMEWORK.stem] * 2)
        self.assertIn("ThirdParty/upstream/NOTICE", evidence["installedFiles"])
        self.assertEqual(evidence["runtimeOutput"], "fixture passed")

    def test_c_uses_the_selected_tracked_source_and_product_receipt(self):
        fixture = "fixtures/consumers/c/product.c"
        receipt = "Artifacts/CFixture.build.json"
        root = self.c_sdk(self.repository(), minimum_macos="27.1", c_receipt=receipt)
        product, _ = self.c_product(root, receipt, minimum_macos="27.1")
        (root / "fixtures/consumers/c/main.c").rename(root / fixture)
        self.commit(root)
        report = self.work / "product.json"
        second_report = self.work / "product-second.json"
        unused_lock = report.with_suffix(".Cargo.lock")
        unused_lock.write_bytes(b"unrelated Rust evidence\n")
        actual_run_c = c_framework._run_c

        def fake_clang(command, *, cwd, env):
            if "clang" in command:
                self.assertEqual((cwd / "main.c").read_bytes(), (root / fixture).read_bytes())
                self.assertIn("-mmacosx-version-min=27.1", command)
                framework = cwd.parent / "install" / FRAMEWORK.name
                self.depfile(cwd, framework / "Headers" / HEADER)
            return SimpleNamespace(stdout="selected fixture passed\n")

        def run_c(*args, **kwargs):
            return actual_run_c(*args, runner=fake_clang, **kwargs)

        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(c_framework, "_run_c", run_c),
            patch.object(c_framework, "_git", wraps=c_framework._git) as tracked,
            c_framework.installed_c_tools(root) as c_tools,
        ):
            for destination in (report, second_report):
                self.cli(
                    root,
                    ["--language", "c", "--evidence", str(destination)],
                    c_fixture=fixture,
                    c_receipt=receipt,
                    c_tools=c_tools,
                )
        self.assertEqual(
            tracked.call_args_list,
            [call(root, "--literal-pathspecs", "ls-files", "-z", "--", fixture)] * 2,
        )
        first_verification, second_verification = product._verify_receipt.call_args_list
        for verification in (first_verification, second_verification):
            self.assertEqual(verification.args, (json.loads((root / receipt).read_bytes()),))
            self.assertTrue(callable(verification.kwargs["capture_outputs"]))
        self.assertIs(
            first_verification.kwargs["receipt_session"],
            second_verification.kwargs["receipt_session"],
        )
        headers = set()
        for destination in (report, second_report):
            evidence = json.loads(destination.read_bytes())
            self.assertEqual(evidence["state"], "passed")
            self.assertEqual(evidence["c"]["runtimeOutput"], "selected fixture passed\n")
            headers.add(evidence["c"]["resolvedFrameworkHeader"])
        self.assertEqual(len(headers), 2)
        self.assertEqual(unused_lock.read_bytes(), b"unrelated Rust evidence\n")

    def test_missing_default_c_fixture_retains_rust_evidence(self):
        root = self.c_sdk(self.repository())
        (root / "fixtures/consumers/c/main.c").unlink()
        self.commit(root)
        report = self.work / "both.json"
        lock = b"# isolated client lock\n"

        def run_rust(root, work, git_url, packages, revision, tree, delivery, resolved):
            resolved(tree, git_package_identity(git_url, revision), lock, {"packages": []})
            return "Rust fixture passed\n"

        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(rust_git, "_run_rust", run_rust),
            self.assertRaises(FileNotFoundError),
        ):
            self.cli(root, ["--evidence", str(report)])
        evidence = json.loads(report.read_bytes())
        self.assertEqual(evidence["state"], "failed")
        self.assertEqual(evidence["rust"]["runtimeOutput"], "Rust fixture passed\n")
        self.assertEqual(report.with_suffix(".Cargo.lock").read_bytes(), lock)

    def test_c_rejects_untracked_fixtures_and_undeclared_receipts(self):
        root = self.c_sdk(self.repository())
        product, _ = self.c_product(root)
        (root / ".gitignore").write_text("/Artifacts/\nignored.c\n", encoding="utf-8")
        for name in ("ignored.c", "receipt.json"):
            (root / name).write_text("fixture", encoding="utf-8")
        for name in ("Artifacts/ignored.json", "Artifacts/tracked.json"):
            shutil.copyfile(root / C_RECEIPT, root / name)
        workspace._git(root, "add", "--force", "--", "Artifacts/tracked.json")
        self.commit(root)
        for index, (arguments, message) in enumerate(
            (
                ({"c_fixture": "ignored.c"}, "must be tracked"),
                ({"c_receipt": "Artifacts/ignored.json"}, "must match a generated SDK product"),
                ({"c_receipt": "Artifacts/tracked.json"}, "must match a generated SDK product"),
                ({"c_receipt": "receipt.json"}, "JSON receipt under Artifacts"),
            )
        ):
            report = self.work / f"invalid-product-{index}.json"
            with (
                self.subTest(arguments=arguments),
                patch.object(sys, "platform", "darwin"),
                self.assertRaisesRegex(ValueError, message),
            ):
                self.cli(root, ["--language", "c", "--evidence", str(report)], **arguments)
            evidence = json.loads(report.read_bytes())
            self.assertEqual(evidence["state"], "failed")
            self.assertIn(message, evidence["failure"])
        product._verify_receipt.assert_not_called()

    def test_c_uses_only_the_declared_and_verified_generated_framework(self):
        root = self.c_sdk(self.repository())
        product, prepare = self.c_product(root)
        product._verify_receipt.side_effect = ValueError("stale native inputs")
        self.commit(root)
        task = self.directory("generated consumer")

        def run(command, *, cwd, env):
            if "clang" in command:
                self.depfile(cwd, task / "install" / FRAMEWORK.name / "Headers" / HEADER)
            return SimpleNamespace(stdout="fixture passed")

        with self.assertRaisesRegex(ValueError, "stale native inputs"):
            c_framework._run_c(root, task, FRAMEWORK, HEADER, None, run)
        self.assertFalse((task / "install").exists())
        product._verify_receipt.side_effect = self.verify_c_receipt
        evidence = c_framework._run_c(root, task, FRAMEWORK, HEADER, None, run)
        prepare.assert_called_with(root, product="fixture", verify=True)
        self.assertEqual(product._verify_receipt.call_count, 2)
        record = json.loads((root / C_RECEIPT).read_bytes())
        product._input_snapshot.assert_called_once_with(
            receipt=record,
            inspector=product._verify_receipt.call_args.kwargs["inspector"],
            tool_inputs=record["toolInputs"],
        )
        self.assertEqual(evidence["runtimeOutput"], "fixture passed")

    @unittest.skipIf(os.name == "nt", "Requires POSIX symlinks")
    def test_c_rejects_escaping_symlinks_and_unapproved_aliases(self):
        root = self.c_sdk(self.repository())
        product, _ = self.c_product(root)
        (root / ".gitignore").write_text("/Artifacts/\n/ignored.c\n", encoding="utf-8")
        (root / "ignored.c").write_text("ignored", encoding="utf-8")
        (root / "alias.c").symlink_to("ignored.c")
        (self.work / "outside.c").write_text("outside", encoding="utf-8")
        (root / "escape.c").symlink_to("../outside.c")
        (root / "receipt.json").write_text("outside Artifacts", encoding="utf-8")
        (root / "Artifacts/escape.json").symlink_to("../receipt.json")
        (root / "Artifacts/alias.json").symlink_to("native-build.json")
        self.commit(root)
        for arguments, diagnostic in (
            ({"c_fixture": "escape.c"}, "inside its declared root"),
            ({"c_receipt": "Artifacts/escape.json"}, "inside its declared root"),
            ({"c_receipt": "Artifacts/alias.json"}, "must match a generated SDK product"),
            ({"c_fixture": "alias.c"}, "must be tracked"),
        ):
            with (
                self.subTest(arguments=arguments),
                patch.object(sys, "platform", "darwin"),
                self.assertRaisesRegex(ValueError, diagnostic),
            ):
                self.cli(root, ["--language", "c"], **arguments)
        product._verify_receipt.assert_not_called()

    def test_c_rejects_invalid_header_evidence_before_runtime(self):
        root = self.c_sdk(self.repository())
        self.c_product(root)
        self.commit(root)
        for index, (paths, error, diagnostic) in enumerate(
            (
                ((), ValueError, "installed SDK header"),
                ((root / FRAMEWORK / "Headers" / HEADER,), ValueError, "installed SDK header"),
                ((self.work / "unavailable.h",), OSError, "unavailable.h"),
            )
        ):
            task = self.directory(f"c-work-{index}")

            def fake_clang(command, *, cwd, env):
                self.assertIn("clang", command)
                header = task / "install" / FRAMEWORK.name / "Headers" / HEADER
                headers = (header, *paths) if paths else ()
                self.depfile(cwd, *headers)
                return SimpleNamespace(stdout="")

            with (
                self.subTest(paths=paths),
                self.assertRaisesRegex(error, diagnostic),
            ):
                c_framework._run_c(root, task, FRAMEWORK, HEADER, None, fake_clang)

    def test_c_rejects_changes_to_installed_payload_during_execution(self):
        root = self.c_sdk(self.repository())
        self.c_product(root)
        self.commit(root)
        task = self.directory("c-work")
        framework = task / "install" / FRAMEWORK.name

        def fake_clang(command, *, cwd, env):
            if "clang" in command:
                self.depfile(cwd, framework / "Headers" / HEADER)
            else:
                (framework / "CFixture").write_bytes(b"changed at runtime")
            return SimpleNamespace(stdout="fixture passed")

        with self.assertRaisesRegex(ValueError, "installed C payload changed"):
            c_framework._run_c(root, task, FRAMEWORK, HEADER, None, fake_clang)

    def test_c_rejects_stale_or_unrecorded_framework_bytes(self):
        root = self.c_sdk()
        binary = root / FRAMEWORK / "CFixture"
        binary.write_bytes(b"changed binary")
        with self.assertRaisesRegex(ValueError, "receipt"):
            self.stage_c(root, "stale-work")
        binary.write_bytes(b"accepted native bytes")
        (root / FRAMEWORK / "unrecorded").write_text("unrecorded", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "differs from its receipt"):
            self.stage_c(root, "extra-work")

    def test_c_checks_outputs_outside_the_selected_framework(self):
        root = self.c_sdk()
        path = root / FRAMEWORK.parent / "Info.plist"
        path.write_bytes(b"retained XCFramework inventory")
        receipt_path = root / C_RECEIPT
        receipt = json.loads(receipt_path.read_bytes())
        receipt["outputs"].update(hashes([path], root))
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        self.stage_c(root, "verified")
        path.write_bytes(b"changed XCFramework inventory")
        with self.assertRaisesRegex(ValueError, "differs from its receipt"):
            self.stage_c(root, "stale")
        path.write_bytes(b"retained XCFramework inventory")
        path.with_name("unrecorded").write_bytes(b"extra outside the selected framework")
        with self.assertRaisesRegex(ValueError, "differs from its receipt"):
            self.stage_c(root, "extra")

    def test_c_rejects_aliased_paths_in_the_receipt(self):
        root = self.c_sdk()
        receipt_path = root / C_RECEIPT
        receipt = json.loads(receipt_path.read_bytes())
        library = (FRAMEWORK / "CFixture").as_posix()
        receipt["outputs"][library.replace("/", "//", 1)] = receipt["outputs"].pop(library)
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "differs from its receipt"):
            self.stage_c(root, "aliased")

    @unittest.skipIf(os.name == "nt", "Requires POSIX symlinks")
    def test_c_rejects_a_framework_copied_from_outside_its_declared_path(self):
        root = self.c_sdk()
        xcframework = root / FRAMEWORK.parent.parent
        external = self.work / "external.xcframework"
        xcframework.rename(external)
        xcframework.symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "inside its declared SDK path"):
            self.stage_c(root, "redirected")

    @unittest.skipIf(os.name == "nt", "Requires POSIX framework symlinks")
    def test_c_keeps_relative_framework_links_but_rejects_escape(self):
        root = self.c_sdk()
        framework = root / FRAMEWORK
        version = framework / "Versions/A"
        version.mkdir(parents=True)
        (framework / "Headers").rename(version / "Headers")
        (framework / "Versions/Current").symlink_to("A", target_is_directory=True)
        (framework / "Headers").symlink_to("Versions/Current/Headers", target_is_directory=True)
        self.receipt(root)
        installed, _, _ = self.stage_c(root, "linked")
        self.assertEqual(
            os.readlink(installed / FRAMEWORK.name / "Headers"), "Versions/Current/Headers"
        )
        (framework / "escape").symlink_to(root / "ThirdParty/upstream/NOTICE")
        self.receipt(root)
        with self.assertRaisesRegex(ValueError, "link escapes"):
            self.stage_c(root, "escaped")

    def test_default_gate_does_not_invoke_mac_framework_on_windows(self):
        root = self.repository()
        with (
            patch.object(sys, "platform", "win32"),
            self.assertRaisesRegex(ValueError, "requires owned macOS"),
        ):
            self.cli(root, [])

    def test_windows_runs_the_same_fixture_for_native_and_emulated_targets(self):
        root = self.repository()
        packages = ("configuration-storage",)
        self.rust_fixture(
            root,
            manifest=(
                '[package]\nname = "outside-client"\nversion = "0.0.0"\nedition = "2024"\n'
                'default-run = "selected"\n[workspace]\n'
                '[[bin]]\nname = "selected"\npath = "src/main.rs"\n'
            ),
        )
        source = root / "fixtures/consumers/rust/src/bin/other.rs"
        source.parent.mkdir()
        source.write_text("fn main() {}\n", encoding="utf-8")
        self.commit(root)
        revision, _ = workspace._source_revision(root, None)
        identity = git_package_identity(GIT_URL, revision)
        original = rust_git._run_rust
        ambiguous = "Select the external Rust fixture binary with default-run"
        wrong_identity = "must retain the exact public SDK Git identities"

        def verify(operation, fields, **options):
            actions.append(operation)
            return type(self).verifier(operation, fields, **options)

        self.prepare_verifier.return_value = verify

        def msvc(architecture, *, environment, target_architecture):
            self.assertEqual((architecture, target_architecture), (host, target_arch))
            for variable in ("GIT_CONFIG_COUNT", "RUSTFLAGS", "CARGO_HOME"):
                self.assertNotIn(variable, environment)
            self.assertEqual(environment["USERPROFILE"], "pinned-toolchains")
            self.assertEqual(environment["TEMP"], environment["TMPDIR"])
            return dict(environment, LIB="prepared-msvc", INCLUDE="prepared-sdk"), None

        def rust(*args, **kwargs):
            def cargo(command, *, cwd, env):
                self.assertEqual(env["RUSTUP_TOOLCHAIN"], "1.99.1")
                self.assertEqual(env["RUSTUP_AUTO_INSTALL"], "0")
                self.assertEqual(env["LIB"], "prepared-msvc")
                self.assertEqual(env["INCLUDE"], "prepared-sdk")
                self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "file")
                if Path(command[0]).suffix == ".exe":
                    actions.append("execute")
                    self.assertEqual(Path(command[0]).name, "selected.exe")
                    self.assertEqual(list(Path(command[1]).iterdir()), [])
                    return SimpleNamespace(stdout="Installed fixture passed\n")
                action = command[1]
                actions.append(action)
                if action == "-vV":
                    triple = windows.MSVC_TARGETS[host]
                    return SimpleNamespace(stdout=f"release: 1.99.1\nhost: {triple}\n")
                if action == "--print":
                    self.assertEqual(command[2:], ["target-libdir", "--target", target])
                    return SimpleNamespace(stdout=str(stdlib))
                if action == "fetch":
                    manifest = tomllib.loads((cwd / "Cargo.toml").read_text(encoding="utf-8"))
                    self.assertEqual(manifest["package"]["default-run"], "selected")
                    self.assertEqual(manifest["bin"], [{"name": "selected", "path": "src/main.rs"}])
                    self.assertEqual(
                        (cwd / "src/main.rs").read_bytes(),
                        (root / "fixtures/consumers/rust/src/main.rs").read_bytes(),
                    )
                    (cwd / "Cargo.lock").write_text(
                        f'[[package]]\nname = "{packages[0]}"\nsource = "{identity}"\n'
                    )
                if action == "metadata":
                    self.assertEqual(command[-2:], ["--filter-platform", target])
                    manifest = Path(env["CARGO_HOME"]) / "Cargo.toml"
                    manifest.touch()
                    return SimpleNamespace(
                        stdout=json.dumps(
                            {
                                "resolve": {"root": "client-package"},
                                "workspace_root": str(cwd),
                                "packages": [
                                    {
                                        "id": "sdk-dependency",
                                        "name": packages[0],
                                        "source": "wrong-source"
                                        if failure == wrong_identity
                                        else identity,
                                        "targets": [{"name": "dependency", "kind": ["bin"]}],
                                        "manifest_path": str(manifest),
                                    },
                                    {
                                        "id": "client-package",
                                        "name": "outside-client",
                                        "default_run": None
                                        if failure in (ambiguous, wrong_identity)
                                        else "selected",
                                        "targets": [
                                            {"name": "other", "kind": ["bin"]},
                                            {"name": "selected", "kind": ["bin"]},
                                        ],
                                        "manifest_path": str(cwd / "Cargo.toml"),
                                    },
                                ],
                            }
                        )
                    )
                if action in {"fetch", "build"}:
                    self.assertEqual(command[command.index("--target") + 1], target)
                    self.assertEqual("--locked" in command, action == "build")
                if action == "build":
                    self.assertIn("--offline", command)
                    self.assertEqual(command[command.index("--bin") + 1], "selected")
                    program = Path(env["CARGO_TARGET_DIR"]) / target / "debug" / "selected.exe"
                    write_pe(program, windows.MSVC_MACHINES[image_arch])
                    messages = [
                        {
                            "reason": "compiler-artifact",
                            "package_id": "client-package",
                            "target": {"name": "selected", "kind": ["bin"]},
                            "executable": str(program),
                        },
                        {"reason": "build-finished", "success": complete},
                    ]
                    return SimpleNamespace(stdout="\n".join(map(json.dumps, messages)))
                return SimpleNamespace(stdout="")

            return original(*args, runner=cargo, **kwargs)

        stdlib = self.directory("target-library")
        stdlib_file = stdlib / "libstd-fixture.rlib"
        cases = (
            ("x64", "x64", "x64", True, True, None),
            ("arm64", "arm64", "arm64", True, True, None),
            ("arm64", "x64", "x64", True, True, None),
            ("arm64", "x64", "arm64", True, True, "Expected target-native x64 PE image"),
            ("arm64", "x64", "x64", False, True, "Install the pinned Rust standard library"),
            ("x64", "x64", "x64", True, False, "successful native build"),
            ("x64", "x64", "x64", True, True, ambiguous),
            ("x64", "x64", "x64", True, True, wrong_identity),
            (
                "x64",
                "arm64",
                "arm64",
                True,
                True,
                "Select the native Windows Rust target or x64 on ARM64",
            ),
        )
        for index, (host, target_arch, image_arch, prepared, complete, failure) in enumerate(cases):
            target = windows.MSVC_TARGETS[target_arch]
            report = self.work / f"windows-consumer-{index}.json"
            actions = []
            if prepared:
                stdlib_file.touch()
            else:
                stdlib_file.unlink()
            with (
                self.subTest(
                    host=host,
                    target=target_arch,
                    image=image_arch,
                    prepared=prepared,
                    complete=complete,
                ),
                patch.object(sys, "platform", "win32"),
                patch.object(windows, "host_architecture", return_value=host),
                patch.object(windows, "native_msvc_environment", side_effect=msvc),
                patch.object(rust_git, "_run_rust", side_effect=rust),
                patch.object(shutil, "which", side_effect=lambda exe, **_: "prepared-" + exe),
                patch.dict(
                    os.environ,
                    {
                        "USERPROFILE": "pinned-toolchains",
                        "RUSTFLAGS": "producer",
                        "GIT_CONFIG_COUNT": "0",
                    },
                ),
            ):
                arguments = ["--windows-architecture", target_arch, "--evidence", str(report)]
                if failure:
                    with self.assertRaisesRegex(ValueError, failure):
                        self.cli(root, arguments)
                else:
                    self.cli(root, arguments)
            evidence = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(evidence["state"], "failed" if failure else "passed")
            if failure:
                self.assertNotIn("execute", actions)
                self.assertNotIn("execution", evidence.get("rust", {}))
                if failure in (ambiguous, wrong_identity):
                    retained = failure == ambiguous
                    self.assertNotIn("build", actions)
                    self.assertEqual(actions.count("Windows Cargo metadata"), 1)
                    self.assertEqual("rust" in evidence, retained)
                    self.assertEqual(report.with_suffix(".Cargo.lock").is_file(), retained)
                    self.assertEqual(report.with_suffix(".cargo-metadata.json").is_file(), retained)
                if (host, target_arch) == ("x64", "arm64"):
                    self.assertEqual(actions, [])
                if not prepared:
                    self.assertEqual(actions, ["-vV", "--print"])
                continue
            self.assertEqual(evidence["rust"]["host"], windows.MSVC_TARGETS[host])
            self.assertEqual(evidence["rust"]["target"], target)
            self.assertEqual(
                evidence["rust"]["execution"], "emulated" if host != target_arch else "native"
            )
            self.assertEqual(evidence["rust"]["runtimeOutput"], "Installed fixture passed\n")
            self.assertNotIn("c", evidence)
            self.assertEqual(
                actions,
                ["-vV"]
                + (["--print"] if host != target_arch else [])
                + [
                    "fixture-dependencies",
                    "fetch",
                    "Cargo.lock",
                    "metadata",
                    "Windows Cargo metadata",
                    "build",
                    "select-executable",
                    "execute",
                ],
            )

    def test_windows_rejects_wrong_compiler_host_before_resolving_dependencies(self):
        root = self.repository()
        packages = ("configuration-storage",)
        self.rust_fixture(root)
        revision, tree = workspace._source_revision(root, None)
        with (
            patch.object(windows, "host_architecture", return_value="arm64"),
            patch.object(windows, "native_msvc_environment", return_value=({"PATH": ""}, None)),
            patch.object(shutil, "which", return_value="prepared-cargo"),
            patch.object(rust_git, "_prepare_git_delivery") as delivery,
            self.assertRaisesRegex(ValueError, "compiler host must match"),
        ):
            rust_git._run_rust(
                root,
                self.directory("windows"),
                GIT_URL,
                packages,
                revision,
                tree,
                root,
                None,
                runner=lambda *_, **__: SimpleNamespace(
                    stdout="release: 1.99.1\nhost: x86_64-pc-windows-msvc\n"
                ),
                windows_architecture="arm64",
            )
        delivery.assert_not_called()
