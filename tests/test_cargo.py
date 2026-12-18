"""Offline dependency fixtures with the locked Rust graph and registry helper."""

import argparse
import copy
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sdk_tooling import cargo as cargo_module
from sdk_tooling import registry_notices
from sdk_tooling.cargo import (
    REGISTRY_NOTICE_INDEX,
    CargoDependencies,
)
from sdk_tooling.ffi import FfiProduct
from sdk_tooling.rust_tools import select_build_rustc
from tests.filesystem_fixtures import symlink_or_skip
from tests.git_fixtures import fixture_git

SOURCE = "registry+https://github.com/rust-lang/crates.io-index"
TARGETS = ("aarch64-apple-darwin", "x86_64-apple-darwin", "aarch64-pc-windows-msvc")


def sha(data):
    return hashlib.sha256(data).hexdigest()


class BuildCompilerTests(unittest.TestCase):
    def test_explicit_and_environment_compilers_use_sdk_relative_paths(self):
        root = Path.cwd() / "sdk fixture"
        env = {"RUSTC": "bin/rustc", "CARGO_BUILD_RUSTC": "other", "PATH": "toolchain/bin"}

        with patch(
            "sdk_tooling.rust_tools.shutil.which", side_effect=lambda command: command
        ) as which:
            self.assertEqual(select_build_rustc(root, env), str(root / "bin" / "rustc"))
            which.assert_called_once_with(env["RUSTC"])
            self.assertNotIn("CARGO_BUILD_RUSTC", env)
            self.assertEqual(
                select_build_rustc(root, env, compiler="rustc"),
                str(root / "toolchain" / "bin" / "rustc"),
            )


class SymlinkFixtureTests(unittest.TestCase):
    def test_windows_missing_symlink_privilege_is_a_skip(self):
        error = OSError("fixture privilege error")
        error.winerror = 1314
        path = Mock()
        path.symlink_to.side_effect = error
        with (
            patch.object(os, "name", "nt"),
            self.assertRaisesRegex(unittest.SkipTest, "WinError 1314"),
        ):
            symlink_or_skip(self, path, "target")
        path.symlink_to.assert_called_once_with("target", target_is_directory=False)

    def test_other_symlink_errors_propagate(self):
        for platform, winerror in (("nt", 5), ("nt", None), ("posix", 1314)):
            with self.subTest(platform=platform, winerror=winerror):
                error = OSError("fixture unrelated error")
                error.winerror = winerror
                path = Mock()
                path.symlink_to.side_effect = error
                with patch.object(os, "name", platform), self.assertRaises(OSError) as raised:
                    symlink_or_skip(self, path, "target", target_is_directory=True)
                self.assertIs(raised.exception, error)


class CargoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        result = subprocess.run(
            [
                "cargo",
                "build",
                "--locked",
                "--target",
                "host-tuple",
                "--message-format=json",
                "-p",
                "sdk-cargo-registry",
                "--bin",
                "sdk-cargo-registry",
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            check=True,
        )
        artifacts = (json.loads(line) for line in result.stdout.splitlines())
        cls.registry_helper = next(
            artifact["executable"]
            for artifact in artifacts
            if artifact["reason"] == "compiler-artifact" and artifact["executable"]
        )

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.root = self.base / "sdk"
        self.root.mkdir()
        (self.root / "Cargo.toml").write_text(
            '[workspace]\nmembers = ["crates/ffi", "crates/core"]\n'
        )
        (self.root / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.99.1"\n')
        self.cache = self.base / "cargo/registry"
        self.env = {
            "PATH": os.environ["PATH"],
            "CARGO_HOME": str(self.cache.parent),
            "GH_TOKEN": "management-secret",
        }
        if os.name == "nt":
            self.env["SystemRoot"] = os.environ["SystemRoot"]
        self.descriptors = {}
        self.locked = []
        self.registry_records = {}
        self.members = []
        self.edges = {target: {} for target in TARGETS}
        self.ffi = self.workspace("sample-ffi", "ffi")
        self.core = self.workspace("sample-core", "core")
        self.dev = self.workspace("dev-only", "dev")
        self.registry = self.registry_package("public-dep")
        for target in TARGETS:
            self.edges[target][self.ffi["id"]] = [
                (self.core["id"], None),
                (self.registry["id"], None),
                (self.dev["id"], "dev"),
            ]
        self.sysroot = self.base / "installed compiler"
        self.sysroot.mkdir()
        self.calls = []
        self.command_patch = patch.object(subprocess, "check_output", side_effect=self.command)
        self.command_patch.start()
        self.addCleanup(self.command_patch.stop)
        self.registry_run = Mock(side_effect=self.run_registry_helper)
        self.enterContext(patch.object(registry_notices.cargo_tools, "run", self.registry_run))
        self.registry_build = self.enterContext(
            patch.object(
                registry_notices.cargo_tools, "build_executable", return_value=self.registry_helper
            )
        )
        self.enterContext(
            patch.object(registry_notices, "subprocess", Mock(run=self.run_graph_helper))
        )

    def workspace(self, name, directory):
        path = self.root / "crates" / directory
        (path / "src").mkdir(parents=True)
        (path / "Cargo.toml").write_text(f'[package]\nname = "{name}"\nversion = "0.1.0"\n')
        (path / "src/lib.rs").write_text("pub fn fixture() {}\n")
        package = {
            "id": "path+" + path.as_uri() + "#0.1.0",
            "name": name,
            "version": "0.1.0",
            "manifest_path": str(path / "Cargo.toml"),
            "source": None,
            "targets": [],
        }
        self.descriptors[package["id"]] = package
        self.members.append(package["id"])
        self.locked.append({"name": name, "version": "0.1.0"})
        return package

    def registry_package(self, name, *, source=SOURCE, index="index-id"):
        directory = name + "-1.2.3"
        crate = self.cache / "src" / index / directory
        archive = self.cache / "cache" / index / (directory + ".crate")
        crate.mkdir(parents=True)
        archive.parent.mkdir(parents=True, exist_ok=True)
        files = {
            "Cargo.toml": f'[package]\nname = "{name}"\nversion = "1.2.3"\n'.encode(),
            "src/lib.rs": b"pub fn upstream() {}\n",
            "LICENSE-MIT": f"Exact upstream license from {source}\n".encode(),
        }
        with tarfile.open(archive, "w:gz") as packed:
            for relative, data in sorted(files.items()):
                member = tarfile.TarInfo(directory + "/" + relative)
                member.size = len(data)
                packed.addfile(member, io.BytesIO(data))
                path = crate / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        package = {
            "id": source + "#" + name + "@1.2.3",
            "name": name,
            "version": "1.2.3",
            "manifest_path": str(crate / "Cargo.toml"),
            "source": source,
            "targets": [],
        }
        checksum = sha(archive.read_bytes())
        self.registry_records[name, "1.2.3", source] = {
            "checksum": checksum,
            "inputs": {name: sha(data) for name, data in files.items()},
        }
        self.descriptors[package["id"]] = package
        self.locked.append(
            {
                "name": name,
                "version": "1.2.3",
                "source": source,
                "checksum": checksum,
            }
        )
        return package

    def run_graph_helper(self, command, *, cwd, env, input, capture_output=False):
        executable, *arguments = command
        self.assertEqual(executable, self.registry_helper)
        return self.registry_run(
            cwd, "cargo-registry", arguments, env=env, input=input, capture_output=capture_output
        )

    def run_registry_helper(self, root, crate, arguments, *, env, input, capture_output=False, **_):
        self.assertEqual((root, crate), (self.root, "cargo-registry"))
        self.assertNotIn("GH_TOKEN", env)
        if arguments != ["verify-selected-notices"]:
            self.assertTrue(capture_output)
        if arguments[0] in ("verify-selected-notices", "prepare-native"):
            # Most graph fixtures use synthetic archives and Cargo descriptors.
            # Exercise production request construction, then inject fixture metadata into Rust.
            request = json.loads(input)
            self.assertNotIn("metadata", request)
            cargo_metadata = request.pop("cargo_metadata")
            self.assertTrue(Path(cargo_metadata["cargo"]).is_absolute())
            metadata_env = env | cargo_metadata["set"]
            for name in cargo_metadata["remove"]:
                metadata_env.pop(name, None)
            self.assertNotIn("GH_TOKEN", metadata_env)
            self.assertEqual(metadata_env["CARGO_NET_OFFLINE"], "true")
            targets = dict.fromkeys(
                target for selection in request["selections"] for target in selection["targets"]
            )
            request["metadata"] = {target: self.metadata(target).decode() for target in targets}
            input = json.dumps(request).encode()
        self.registry_result = subprocess.run(
            [self.registry_helper, *arguments], cwd=root, env=env, input=input, capture_output=True
        )
        return self.registry_result

    def add_git(self, *, root_crate=False):
        return self.commit_git_source(self.create_git_source(root_crate=root_crate))

    def create_git_source(self, *, root_crate=False):
        self.git_root = self.base / "private checkout"
        crate = self.git_root if root_crate else self.git_root / "crates/private"
        (crate / "src").mkdir(parents=True)
        fixture_git(self.git_root, "init", "--quiet", "--object-format=sha1")
        fixture_git(self.git_root, "config", "core.autocrlf", "false")
        fixture_git(self.git_root, "config", "core.symlinks", "true")
        if not root_crate:
            (self.git_root / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/private"]\n')
        (crate / "Cargo.toml").write_text('[package]\nname = "private-dep"\nversion = "0.3.0"\n')
        (crate / "src/lib.rs").write_text("pub fn private_source() {}\n")
        (crate / "build.rs").write_text("fn main() {}\n")
        return crate

    def commit_git_source(self, crate):
        fixture_git(self.git_root, "add", "--all")
        fixture_git(self.git_root, "commit", "--quiet", "-m", "Fixture")
        self.git_sha = fixture_git(self.git_root, "rev-parse", "HEAD")
        source = (
            "git+https://github.com/naviapps/LicenseKit.git?rev="
            + self.git_sha
            + "#"
            + self.git_sha
        )
        package = {
            "id": source + "#private-dep@0.3.0",
            "name": "private-dep",
            "version": "0.3.0",
            "source": source,
            "manifest_path": str(crate / "Cargo.toml"),
            "targets": [],
        }
        self.descriptors[package["id"]] = package
        self.locked.append({"name": "private-dep", "version": "0.3.0", "source": source})
        for target in TARGETS:
            self.edges[target][self.ffi["id"]].append((package["id"], None))
        return package

    def command(self, arguments, **options):
        self.calls.append((arguments, options))
        self.assertNotIn("GH_TOKEN", options["env"])
        self.assertEqual(options["env"]["CARGO_NET_OFFLINE"], "true")
        if arguments[0] == "cargo":
            self.assertEqual(
                arguments[1:7],
                ["metadata", "--locked", "--offline", "--format-version", "1", "--filter-platform"],
            )
            return self.metadata(arguments[-1])
        self.fail("Unexpected native command in fixture: " + repr(arguments))

    def metadata(self, target):
        nodes = [
            {
                "id": package["id"],
                "features": ["selected"],
                "deps": [
                    {"pkg": identity, "dep_kinds": [{"kind": kind, "target": None}]}
                    for identity, kind in self.edges[target].get(package["id"], [])
                ],
            }
            for package in self.descriptors.values()
        ]
        return json.dumps(
            {
                "workspace_root": str(self.root),
                "workspace_members": self.members,
                "packages": list(self.descriptors.values()),
                "resolve": {"nodes": nodes},
            }
        ).encode()

    def write_lock(self):
        sections = []
        for item in self.locked:
            sections.append(
                "[[package]]\n"
                + "\n".join(key + " = " + json.dumps(value) for key, value in item.items())
            )
        (self.root / "Cargo.lock").write_text("version = 4\n\n" + "\n\n".join(sections))

    def prepare(self, targets=TARGETS, **options):
        self.write_lock()
        return CargoDependencies.prepare_native(
            self.root, self.env, ["sample-ffi"], targets, **options
        )

    def dependencies(self, targets=TARGETS):
        graph, _ = self.prepare(targets)
        return graph

    def select(self, package, target=None, kind=None):
        for triple in (target,) if target else TARGETS:
            self.edges[triple][self.ffi["id"]].append((package["id"], kind))

    def test_selected_graph_unions_platform_build_dependencies_and_excludes_dev(self):
        build = self.workspace("build-helper", "build-helper")
        windows = self.registry_package("windows-dep")
        self.select(build, kind="build")
        self.select(windows, target=TARGETS[2])
        dependencies = self.dependencies()
        self.assertEqual(
            [p["name"] for p in dependencies.workspace_packages],
            ["build-helper", "sample-core", "sample-ffi"],
        )
        self.assertEqual(
            [p["name"] for p in dependencies.packages],
            ["build-helper", "public-dep", "sample-core", "sample-ffi", "windows-dep"],
        )
        records = dependencies.provenance()["packages"]
        self.assertEqual(
            next(p for p in records if p["name"] == "windows-dep")["features"],
            {TARGETS[2]: ["selected"]},
        )

    def test_native_graph_rejects_metadata_from_another_workspace(self):
        def unrelated_workspace(target):
            metadata = json.loads(original(target))
            metadata["workspace_root"] = str(self.base)
            return json.dumps(metadata).encode()

        original = self.metadata
        with (
            patch.object(self, "metadata", side_effect=unrelated_workspace),
            self.assertRaisesRegex(RuntimeError, "different workspace root"),
        ):
            self.dependencies(targets=TARGETS[:1])
        self.registry_run.assert_called_once()

    def test_native_graph_normalizes_repeated_roots_and_targets(self):
        self.write_lock()
        dependencies, _ = CargoDependencies.prepare_native(
            self.root,
            self.env,
            ["sample-ffi", "sample-core", "sample-ffi"],
            [TARGETS[1], TARGETS[0], TARGETS[1]],
        )
        self.assertEqual(dependencies.roots, ["sample-core", "sample-ffi"])
        self.assertEqual(dependencies.targets, sorted(TARGETS[:2]))

    def test_selected_graph_rejects_changed_cargo_descriptors_across_targets(self):
        def changed_descriptor(target):
            metadata = json.loads(original(target))
            if target == TARGETS[1]:
                for package in metadata["packages"]:
                    if package["id"] == self.registry["id"]:
                        package["metadata"] = {"description": "Changed on the second target"}
            return json.dumps(metadata).encode()

        original = self.metadata
        with (
            patch.object(self, "metadata", side_effect=changed_descriptor),
            self.assertRaisesRegex(
                RuntimeError, "Cargo package descriptor changed between targets"
            ),
        ):
            self.dependencies()

    def test_registry_notices_verifies_only_selected_registry_packages_in_one_helper_run(self):
        from sdk_tooling.__main__ import main

        dev = self.registry_package("unused-dev")
        self.select(dev, kind="dev")
        ignored_license = Path(dev["manifest_path"]).with_name("LICENSE-MIT")
        ignored_license.write_bytes(b"changed dev-only license")
        self.add_git()
        (self.git_root / "crates/private/src/lib.rs").write_bytes(b"changed Git source")
        self.write_lock()
        args = [
            "registry-notices",
            "--package",
            "sample-ffi",
            "--target",
            TARGETS[1],
            "--target",
            TARGETS[0],
            "--target",
            TARGETS[1],
        ]
        with (
            patch.object(Path, "cwd", return_value=self.root),
            patch.object(os, "environ", self.env),
        ):
            self.assertEqual(main(args), 0)
            self.assertEqual(
                self.registry_result.stdout,
                b"Verified registry dependency notices against the locked Cargo archives.\n",
            )
            self.registry_run.assert_called_once()
            self.assertEqual(
                self.registry_run.call_args.args,
                (self.root, "cargo-registry", ["verify-selected-notices"]),
            )
            self.assertEqual(self.calls, [])

            selected_license = Path(self.registry["manifest_path"]).with_name("LICENSE-MIT")
            selected_license.write_bytes(b"changed selected license")
            self.assertEqual(main(args), 1)
            self.assertEqual(self.registry_result.stdout, b"")
            self.assertIn(b"differ", self.registry_result.stderr)

    def test_build_preparation_shares_metadata_and_verifies_each_exact_registry_request_once(self):
        other = self.workspace("other-ffi", "other")
        notice_only = self.registry_package("notice-only")
        mirror = self.registry_package(
            "public-dep", source="sparse+https://example.com/index/", index="mirror-index"
        )
        manifest = Path(self.registry["manifest_path"])
        second_crate = self.cache / "src/other-index" / manifest.parent.name
        shutil.copytree(manifest.parent, second_crate)
        original_archive = self.cache / "cache/index-id" / f"{second_crate.name}.crate"
        cloned_archive = self.cache / "cache/other-index" / original_archive.name
        cloned_archive.parent.mkdir()
        shutil.copyfile(original_archive, cloned_archive)
        other_path = self.registry | {
            "id": "public-dep-other-path",
            "manifest_path": str(second_crate / manifest.name),
        }
        self.descriptors[other_path["id"]] = other_path
        self.select(other_path, target=TARGETS[0])
        self.select(mirror, target=TARGETS[0])
        self.edges[TARGETS[2]][other["id"]] = [
            (package["id"], None) for package in (self.registry, notice_only)
        ]
        self.write_lock()
        product = FfiProduct(self.root, symbol_prefix="sample_", notice_packages=("other-ffi",))
        dependencies, snapshot = product.prepare_dependencies(
            self.env, targets=TARGETS[:2], windows_target=TARGETS[2]
        )
        self.assertEqual(self.calls, [])
        self.registry_run.assert_called_once()
        self.registry_build.assert_called_once()
        command = self.registry_run.call_args
        self.assertEqual(
            command.args, (self.root, "cargo-registry", ["prepare-native", "ThirdParty"])
        )
        request = json.loads(command.kwargs["input"])
        self.assertEqual(
            request["selections"],
            [
                {"roots": ["sample-ffi"], "targets": sorted(TARGETS[:2])},
                {"roots": ["other-ffi"], "targets": sorted(TARGETS)},
            ],
        )
        receipt = dependencies.configure_remaps(
            self.env.copy(), sysroot=self.sysroot, registry_snapshot=snapshot
        )

        def key(package):
            return tuple(package[name] for name in ("name", "version", "source", "manifest_path"))

        self.assertEqual(
            {key(row) for row in dependencies.packages if row["source"]},
            {key(self.registry), key(other_path), key(mirror)},
        )
        self.assertEqual(
            set(snapshot.cache_ids),
            {key(self.registry), key(other_path), key(mirror), key(notice_only)},
        )
        self.assertFalse((self.root / "ThirdParty").exists())
        self.assertEqual(receipt["roots"], ["sample-ffi"])
        self.assertEqual(receipt["targets"], sorted(TARGETS[:2]))
        self.assertCountEqual(
            [package["name"] for package in receipt["packages"]],
            ["sample-core", "sample-ffi", "public-dep", "public-dep", "public-dep"],
        )
        for package in receipt["packages"]:
            if package["name"] == "public-dep":
                identity = (package["name"], package["version"], package["source"])
                self.assertEqual(package["inputs"], self.registry_records[identity]["inputs"])

        self.select(other, target=TARGETS[0])
        original_env = self.env.copy()
        current = product.dependency_provenance(self.env, targets=TARGETS[:2])
        self.assertIn("other-ffi", {package["name"] for package in current["packages"]})
        standalone = self.registry_run.call_args
        self.assertEqual(standalone.args, (self.root, "cargo-registry", ["prepare-native"]))
        self.assertEqual(standalone.kwargs["env"]["CARGO_NET_OFFLINE"], "true")
        self.assertEqual(
            json.loads(standalone.kwargs["input"])["selections"],
            [{"roots": ["sample-ffi"], "targets": sorted(TARGETS[:2])}],
        )
        self.assertEqual(self.calls, [])
        self.assertEqual(self.env, original_env)

    def test_native_preparation_rejects_remote_credentials_before_using_source_paths(self):
        other = self.workspace("notice-ffi", "notice")
        notice_only = self.registry_package("notice-only")
        self.edges[TARGETS[2]][other["id"]] = [(notice_only["id"], None)]
        product = FfiProduct(self.root, symbol_prefix="sample_", notice_packages=("notice-ffi",))

        for package, source in (
            (self.registry, "registry+file:///invalid"),
            (self.registry, "registry+https://private-user@example.com/index"),
            (notice_only, "sparse+https://example.com/index?ToKeN=fixture-credential"),
        ):
            with (
                self.subTest(source=source),
                patch.dict(package, source=source, manifest_path="unusable manifest"),
                self.assertRaisesRegex(RuntimeError, "credential-free remote identity") as error,
            ):
                self.write_lock()
                product.prepare_dependencies(
                    self.env, targets=TARGETS[:2], windows_target=TARGETS[2]
                )
            self.assertNotIn(source, str(error.exception))
            self.assertNotIn("unusable manifest", str(error.exception))

    def test_registry_snapshot_requires_the_exact_lock_bytes_used_in_the_receipt(self):
        dependencies, snapshot = self.prepare()
        lock = self.root / "Cargo.lock"
        original = lock.read_bytes()
        self.assertEqual(
            dependencies.provenance(registry_snapshot=snapshot)["workspaceInputs"]["Cargo.lock"],
            sha(original),
        )
        lock.write_bytes(original + b"\n# edited after registry verification\n")
        with self.assertRaisesRegex(RuntimeError, "Cargo.lock"):
            dependencies.provenance(registry_snapshot=snapshot)
        with self.assertRaisesRegex(RuntimeError, "Cargo.lock"):
            dependencies.provenance()
        self.registry_run.assert_called_once()

    def test_registry_snapshot_must_admit_every_selected_workspace_and_git_identity(self):
        other = self.workspace("other-ffi", "other")
        git = self.add_git()
        for target in TARGETS:
            self.edges[target][self.ffi["id"]].remove((git["id"], None))
        _, snapshot = self.prepare()
        for package in (other, git):
            self.select(package)
            changed = self.dependencies()
            with (
                self.subTest(package=package["name"]),
                self.assertRaisesRegex(RuntimeError, "Cargo dependency selection changed"),
            ):
                changed.provenance(registry_snapshot=snapshot)
            for target in TARGETS:
                self.edges[target][self.ffi["id"]].remove((package["id"], None))

    def test_registry_snapshot_detects_a_cache_alias_retargeted_to_identical_bytes(self):
        cargo_home = self.cache.parent
        alias = self.base / "alias"
        symlink_or_skip(self, alias, cargo_home, target_is_directory=True)
        manifest = Path(self.registry["manifest_path"]).relative_to(cargo_home)
        self.registry["manifest_path"] = str(alias / manifest)
        initial_graph, initial = self.prepare()

        replacement = self.base / "replacement"
        shutil.copytree(cargo_home, replacement)
        alias.unlink()
        symlink_or_skip(self, alias, replacement, target_is_directory=True)
        current_graph, current = self.prepare(offline=True)
        self.assertEqual(
            initial_graph.provenance(registry_snapshot=initial),
            current_graph.provenance(registry_snapshot=current),
        )
        self.assertEqual(initial.cache_ids.keys(), current.cache_ids.keys())
        self.assertNotEqual(initial.cache_ids, current.cache_ids)
        self.assertNotEqual(initial, current)

        self.registry["manifest_path"] = str(replacement / manifest)
        changed = self.dependencies()
        with self.assertRaisesRegex(RuntimeError, "Cargo dependency selection changed"):
            changed.provenance(registry_snapshot=initial)

    def test_macos_script_roots_come_from_selected_declared_targets(self):
        core = next(
            package for package in self.descriptors.values() if package["name"] == "sample-core"
        )
        script = self.root / "crates/core/scripts/generate.rs"
        script.parent.mkdir()
        script.write_text("fn main() {}")
        core["targets"] = [{"kind": ["custom-build"], "src_path": str(script)}]
        fallback = self.root / "crates/ffi/build.rs"
        fallback.write_text("fn main() {}")
        unrelated = self.workspace("unrelated-script", "unrelated")
        unrelated["targets"] = [
            {"kind": ["custom-build"], "src_path": str(self.root / "crates/unrelated/build.rs")}
        ]
        _, snapshot = self.prepare(TARGETS[:2], script_roots=True)
        self.assertEqual(snapshot.script_roots, ("crates/core",))
        self.assertIn(
            "crates/ffi/build.rs",
            next(
                package
                for package in snapshot.provenance["packages"]
                if package["name"] == "sample-ffi"
            )["inputs"],
        )

    def test_declared_macos_script_cannot_escape_its_package_input_root(self):
        core = next(
            package for package in self.descriptors.values() if package["name"] == "sample-core"
        )
        shared = self.root / "crates/shared/build.rs"
        shared.parent.mkdir()
        shared.write_text("fn main() {}")
        for script in (self.root / "crates/core/../shared/build.rs", shared):
            core["targets"] = [{"kind": ["custom-build"], "src_path": str(script)}]
            with (
                self.subTest(script=script),
                self.assertRaisesRegex(RuntimeError, "package input root"),
            ):
                self.prepare(TARGETS[:2], script_roots=True)
            _, snapshot = self.prepare(TARGETS[:2])
            self.assertEqual(snapshot.script_roots, ())
            record = next(
                package
                for package in snapshot.provenance["packages"]
                if package["name"] == "sample-core"
            )
            self.assertIn("crates/shared/build.rs", record["inputs"])

    def test_macos_script_root_rejects_a_package_directory_with_parent_traversal(self):
        core = next(
            package for package in self.descriptors.values() if package["name"] == "sample-core"
        )
        (self.root / "crates/core/build.rs").write_text("fn main() {}")
        directory = self.root / "crates/core/../core"
        core["manifest_path"] = str(directory / "Cargo.toml")
        core["targets"] = [{"kind": ["custom-build"], "src_path": str(directory / "build.rs")}]
        with self.assertRaisesRegex(RuntimeError, "escapes its selected source root"):
            self.prepare(TARGETS[:2], script_roots=True)

    def test_provenance_contains_workspace_build_inputs_without_local_absolute_paths(self):
        (self.root / "crates/core/build.rs").write_text("fn main() {}\n")
        (self.root / ".cargo").mkdir()
        (self.root / ".cargo/config.toml").write_text("[build]\nincremental = false\n")
        dependencies = self.dependencies()
        provenance = dependencies.provenance()
        self.assertEqual(provenance, dependencies.provenance())
        self.assertNotIn(str(self.base), json.dumps(provenance, sort_keys=True))
        self.assertIn(".cargo/config.toml", provenance["workspaceInputs"])
        core = next(p for p in provenance["packages"] if p["name"] == "sample-core")
        self.assertIn("crates/core/build.rs", core["inputs"])
        (self.root / "crates/core/build.rs").write_text("fn main() { changed(); }\n")
        self.assertNotEqual(provenance, self.dependencies().provenance())

    def test_provenance_records_a_package_at_the_workspace_root(self):
        manifest = self.root / "Cargo.toml"
        manifest.write_text('[package]\nname = "sample-ffi"\nversion = "0.1.0"\n')
        self.ffi["manifest_path"] = str(manifest)
        receipt = self.dependencies().provenance()
        record = next(row for row in receipt["packages"] if row["name"] == "sample-ffi")
        self.assertEqual(record["inputs"], {"Cargo.toml": sha(manifest.read_bytes())})

    def test_workspace_snapshot_reuses_shared_manifest_bytes_for_all_packages(self):
        shared = self.root / "crates/Cargo.toml"
        shared.write_bytes(b"[workspace]\n")
        old_digest = sha(shared.read_bytes())
        dependencies, snapshot = self.prepare()
        shared.write_bytes(b"[workspace]\n# Changed after capture\n")
        captured = dependencies.provenance(registry_snapshot=snapshot)
        self.assertEqual(captured["workspaceInputs"]["crates/Cargo.toml"], old_digest)
        for package in captured["packages"]:
            if package["source"] == "workspace":
                self.assertEqual(package["inputs"]["crates/Cargo.toml"], old_digest)
        fresh = self.dependencies().provenance()
        self.assertEqual(fresh["workspaceInputs"]["crates/Cargo.toml"], sha(shared.read_bytes()))

    def test_workspace_config_is_captured_through_a_cargo_directory_alias(self):
        cargo = self.base / "shared cargo config"
        cargo.mkdir()
        config = cargo / "config.toml"
        config.write_bytes(b"[build]\nincremental = false\n")
        symlink_or_skip(self, self.root / ".cargo", cargo, target_is_directory=True)
        provenance = self.dependencies().provenance()
        self.assertEqual(
            provenance["workspaceInputs"][".cargo/config.toml"], sha(config.read_bytes())
        )

    def test_workspace_records_leave_production_rust_inputs_to_compiler_dep_info(self):
        dependencies = self.dependencies()
        before = dependencies.provenance()
        core = next(p for p in before["packages"] if p["name"] == "sample-core")
        self.assertEqual(set(core["inputs"]), {"Cargo.toml", "crates/core/Cargo.toml"})
        (self.root / "crates/core/src/tests.rs").write_text("#[test] fn test_only() {}\n")
        self.assertEqual(before, self.dependencies().provenance())
        # Actual production .rs fingerprints also belong to NativeBuilder's
        # compiler dep-info, not this Cargo metadata record.
        (self.root / "crates/core/src/lib.rs").write_text("pub fn production_edit() {}\n")
        self.assertEqual(before, self.dependencies().provenance())

    def test_workspace_custom_build_target_is_fingerprinted(self):
        script = self.root / "crates/core/scripts/build-custom.rs"
        script.parent.mkdir()
        script.write_text("fn main() {}\n")
        self.core["targets"] = [{"kind": ["custom-build"], "src_path": str(script)}]
        dependencies = self.dependencies()
        before = dependencies.provenance()
        core = next(p for p in before["packages"] if p["name"] == "sample-core")
        self.assertIn("crates/core/scripts/build-custom.rs", core["inputs"])
        script.write_text("fn main() { changed(); }\n")
        self.assertNotEqual(before, self.dependencies().provenance())

    def test_workspace_manifest_build_path_is_resolved_within_workspace(self):
        manifest = self.root / "crates/core/Cargo.toml"
        script = self.root / "crates/ffi/configure build.rs"
        script.write_text("fn main() {}\n")
        for path in ("../ffi/configure build.rs", script.as_posix()):
            with self.subTest(path=path):
                manifest.write_text(f'[package]\nbuild = "{path}"\n')
                provenance = self.dependencies().provenance()
                core = next(p for p in provenance["packages"] if p["name"] == "sample-core")
                self.assertEqual(
                    core["inputs"]["crates/ffi/configure build.rs"], sha(script.read_bytes())
                )

    def test_disabled_workspace_build_script_is_not_a_build_input(self):
        manifest = self.root / "crates/core/Cargo.toml"
        manifest.write_text(manifest.read_text() + "build = false\n")
        script = manifest.parent / "build.rs"
        script.write_text("unused build script")
        dependencies = self.dependencies()
        before = dependencies.provenance()
        script.write_text("unused edit")
        self.assertEqual(before, self.dependencies().provenance())

    def test_workspace_build_script_cannot_escape(self):
        outside = self.base / "outside-build.rs"
        outside.write_text("fn main() {}\n")
        self.core["targets"] = [{"kind": ["custom-build"], "src_path": str(outside)}]
        with self.assertRaisesRegex(RuntimeError, "escapes"):
            self.dependencies().provenance()

    def test_workspace_build_script_cannot_use_a_drive_relative_component(self):
        script = self.root / "crates/core/C:configure.rs"
        self.core["targets"] = [{"kind": ["custom-build"], "src_path": str(script)}]
        with self.assertRaisesRegex(RuntimeError, "escapes"):
            self.dependencies().provenance()

    def test_workspace_build_script_cannot_follow_a_link(self):
        outside = self.base / "outside-build.rs"
        outside.write_text("fn main() {}\n")
        linked = self.root / "crates/core/build.rs"
        symlink_or_skip(self, linked, outside)
        self.core["targets"] = [{"kind": ["custom-build"], "src_path": str(linked)}]
        with self.assertRaisesRegex(RuntimeError, "contains a link"):
            self.dependencies().provenance()

    def test_locked_git_checkout_rejects_wrong_metadata_source_or_lock_version(self):
        package = self.add_git()
        url = "https://github.com/naviapps/LicenseKit.git"
        checkout = {"private-dep": {"git": url, "rev": self.git_sha}}
        source = package["source"]
        self.write_lock()
        with patch.object(subprocess, "check_output", side_effect=self.command):
            for invalid in (None, source.replace("?rev=", "?branch=")):
                with (
                    self.subTest(source=invalid),
                    self.assertRaisesRegex(ValueError, "metadata must select one immutable"),
                ):
                    package["source"] = invalid
                    cargo_module.locked_git_checkouts(
                        self.root, checkout, target=TARGETS[0], environment=self.env
                    )
            package["source"] = source
            package["version"] = "9.0.0"
            with self.assertRaisesRegex(RuntimeError, "no exact Cargo.lock identity"):
                cargo_module.locked_git_checkouts(
                    self.root, checkout, target=TARGETS[0], environment=self.env
                )

    def test_locked_git_checkout_rejects_head_at_another_commit(self):
        self.add_git()
        checkout = {
            "private-dep": {
                "git": "https://github.com/naviapps/LicenseKit.git",
                "rev": self.git_sha,
            }
        }
        self.write_lock()
        fixture_git(self.git_root, "commit", "--quiet", "--allow-empty", "-m", "Another revision")
        with self.assertRaisesRegex(ValueError, "checkout for private-dep differs"):
            cargo_module.locked_git_checkouts(
                self.root, checkout, target=TARGETS[0], environment=self.env
            )

    def test_locked_git_checkout_resolves_nested_manifest_within_reported_root(self):
        package = self.add_git()
        url = "https://github.com/naviapps/LicenseKit.git"
        checkout = {"private-dep": {"git": url, "rev": self.git_sha}}
        self.write_lock()
        (Path(package["manifest_path"]).parent / "src/lib.rs").write_text("dirty but discoverable")
        self.assertEqual(
            cargo_module.locked_git_checkouts(
                self.root, checkout, target=TARGETS[0], environment=self.env
            ),
            {url: self.git_root},
        )

        call = self.registry_run.call_args
        self.assertEqual(call.args, (self.root, "cargo-registry", ["resolve-git-checkouts"]))
        self.assertFalse(call.kwargs["target_dir"].is_relative_to(self.root))
        self.assertFalse(call.kwargs["target_dir"].exists())
        helper_env = call.kwargs["env"]
        self.assertEqual(helper_env["CARGO_HOME"], self.env["CARGO_HOME"])
        self.assertEqual(helper_env["CARGO_NET_OFFLINE"], "true")

    def test_locked_git_checkout_requires_the_expected_workspace(self):
        self.add_git()
        url = "https://github.com/naviapps/LicenseKit.git"
        checkout = {"private-dep": {"git": url, "rev": self.git_sha}}
        self.write_lock()

        def report_unrelated_workspace(arguments, **options):
            metadata = json.loads(self.command(arguments, **options))
            metadata["workspace_root"] = str(self.base)
            return json.dumps(metadata).encode()

        with (
            patch.object(subprocess, "check_output", side_effect=report_unrelated_workspace),
            self.assertRaisesRegex(RuntimeError, "different workspace root"),
        ):
            cargo_module.locked_git_checkouts(
                self.root, checkout, target=TARGETS[0], environment=self.env
            )

    def test_git_requires_exact_lock_identity_clean_head_and_source_bytes(self):
        self.add_git()
        dependencies = self.dependencies()
        provenance = dependencies.provenance()
        private = next(p for p in provenance["packages"] if p["name"] == "private-dep")
        self.assertIn("Cargo.toml", private["inputs"])
        self.assertIn("crates/private/build.rs", private["inputs"])
        self.assertNotIn(str(self.base), json.dumps(private))
        (self.git_root / "crates/private/src/lib.rs").write_text("changed source")
        with self.assertRaisesRegex(RuntimeError, "must be clean"):
            self.dependencies()

    def test_git_unreported_dirty_bytes_are_compared_to_commit_objects(self):
        self.add_git()
        relative = "crates/private/src/lib.rs"
        fixture_git(self.git_root, "update-index", "--assume-unchanged", relative)
        (self.git_root / relative).write_text("edited but status omitted it")
        self.assertEqual(fixture_git(self.git_root, "status", "--porcelain=v1"), "")
        with self.assertRaisesRegex(RuntimeError, "bytes differ"):
            self.dependencies()

    def test_git_staged_change_is_dirty_when_worktree_bytes_match_the_commit(self):
        self.add_git()
        relative = "crates/private/src/lib.rs"
        path = self.git_root / relative
        original = path.read_bytes()
        path.write_bytes(b"staged change\n")
        fixture_git(self.git_root, "add", "--", relative)
        path.write_bytes(original)
        with self.assertRaisesRegex(RuntimeError, "must be clean"):
            self.dependencies()

    def assert_git_cargo_marker_preserves_source_inventory(self, *, root_crate):
        self.add_git(root_crate=root_crate)
        dependencies = self.dependencies()
        before = dependencies.provenance()
        (self.git_root / ".cargo-ok").write_bytes(b"ok")
        self.assertEqual(self.dependencies().provenance(), before)

    def test_git_subcrate_accepts_only_cargo_root_marker_without_new_source_inputs(self):
        self.assert_git_cargo_marker_preserves_source_inventory(root_crate=False)

    def test_git_root_crate_accepts_only_cargo_root_marker_without_new_source_inputs(self):
        self.assert_git_cargo_marker_preserves_source_inventory(root_crate=True)

    def test_git_other_untracked_paths_are_not_cargo_markers(self):
        self.add_git()
        for paths in (
            ("other-untracked",),
            (".cargo-ok", "other-untracked"),
            ("crates/private/.cargo-ok",),
        ):
            with self.subTest(paths=paths):
                for path in paths:
                    (self.git_root / path).write_bytes(b"ok")
                try:
                    with self.assertRaisesRegex(RuntimeError, "must be clean"):
                        self.dependencies()
                finally:
                    for path in paths:
                        (self.git_root / path).unlink()

    def test_git_modified_tracked_cargo_root_marker_is_rejected(self):
        crate = self.create_git_source()
        marker = self.git_root / ".cargo-ok"
        marker.write_bytes(b"committed")
        self.commit_git_source(crate)
        marker.write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "must be clean"):
            self.dependencies()

    def test_git_cargo_root_marker_does_not_hide_dirty_source(self):
        self.add_git()
        (self.git_root / ".cargo-ok").write_bytes(b"ok")
        (self.git_root / "crates/private/src/lib.rs").write_bytes(b"changed source\n")
        with self.assertRaisesRegex(RuntimeError, "must be clean"):
            self.dependencies()

    def test_git_dependency_only_verifies_selected_crate_and_ancestor_manifests(self):
        crate = self.create_git_source()
        relative = "crates/unrelated/src/lib.rs"
        unrelated = self.git_root / relative
        unrelated.parent.mkdir(parents=True)
        unrelated.write_text("// independent SDK crate\n")
        self.commit_git_source(crate)
        dependencies = self.dependencies()
        result = dependencies.provenance()
        private = next(p for p in result["packages"] if p["name"] == "private-dep")
        self.assertEqual(
            private["inputs"],
            {
                path: sha((self.git_root / path).read_bytes())
                for path in (
                    "Cargo.toml",
                    "crates/private/Cargo.toml",
                    "crates/private/build.rs",
                    "crates/private/src/lib.rs",
                )
            },
        )
        fixture_git(self.git_root, "update-index", "--assume-unchanged", relative)
        unrelated.write_text("// unselected bytes differing from their commit\n")
        self.assertEqual(self.dependencies().provenance(), result)

    def test_git_dependency_verifies_a_shared_build_script(self):
        crate = self.create_git_source()
        manifest = crate / "Cargo.toml"
        manifest.write_text(manifest.read_text() + 'build = "../../shared.rs"\n')
        path = self.git_root / "shared.rs"
        path.write_text("fn main() {}\n")
        self.commit_git_source(crate)
        dependencies = self.dependencies()
        private = next(
            package
            for package in dependencies.provenance()["packages"]
            if package["name"] == "private-dep"
        )
        self.assertEqual(private["inputs"]["shared.rs"], sha(path.read_bytes()))

        fixture_git(self.git_root, "update-index", "--assume-unchanged", "shared.rs")
        path.write_text('fn main() { println!("changed shared input"); }\n')
        with self.assertRaisesRegex(RuntimeError, "bytes differ"):
            self.dependencies()

    def test_git_dependency_ignores_tracked_framework_symlinks_outside_selected_crate(self):
        crate = self.create_git_source()
        framework = (
            self.git_root
            / "Artifacts/CLicenseKit.xcframework/macos-arm64_x86_64/CLicenseKit.framework"
        )
        (framework / "Versions/A/Headers").mkdir(parents=True)
        (framework / "Versions/A/Headers/license.h").write_text("// prebuilt framework header\n")
        (framework / "Versions/A/CLicenseKit").write_bytes(b"prebuilt Mach-O fixture")
        symlink_or_skip(self, framework / "Versions/Current", "A", target_is_directory=True)
        symlink_or_skip(
            self, framework / "Headers", "Versions/Current/Headers", target_is_directory=True
        )
        symlink_or_skip(self, framework / "CLicenseKit", "Versions/Current/CLicenseKit")
        self.commit_git_source(crate)
        result = self.dependencies().provenance()
        private = next(p for p in result["packages"] if p["name"] == "private-dep")
        self.assertTrue(all(not path.startswith("Artifacts/") for path in private["inputs"]))

    def test_git_selected_source_symlink_is_rejected_without_following_its_target(self):
        crate = self.create_git_source()
        outside = self.base / "outside.rs"
        outside.write_text("private outside bytes")
        path = crate / "src/lib.rs"
        path.unlink()
        symlink_or_skip(self, path, outside)
        self.commit_git_source(crate)
        with self.assertRaisesRegex(RuntimeError, "link|regular file"):
            self.dependencies().provenance()

    def test_git_selected_source_directory_link_is_rejected(self):
        crate = self.create_git_source()
        outside = self.base / "outside-source"
        outside.mkdir()
        (outside / "other.rs").write_text("outside")
        symlink_or_skip(self, crate / "src/alias", outside, target_is_directory=True)
        self.commit_git_source(crate)
        with self.assertRaisesRegex(RuntimeError, "link|regular file"):
            self.dependencies().provenance()

    def test_git_selected_source_submodule_is_rejected(self):
        crate = self.create_git_source()
        nested = crate / "src/nested"
        nested.mkdir()
        fixture_git(nested, "init", "--quiet", "--object-format=sha1")
        fixture_git(nested, "commit", "--quiet", "--allow-empty", "-m", "Nested fixture")
        self.commit_git_source(crate)
        self.assertEqual(fixture_git(self.git_root, "status", "--porcelain=v1"), "")
        with self.assertRaisesRegex(RuntimeError, "submodule"):
            self.dependencies().provenance()

    def test_git_missing_tracked_selected_source_cannot_pass_as_a_smaller_inventory(self):
        self.add_git()
        relative = "crates/private/src/lib.rs"
        fixture_git(self.git_root, "update-index", "--assume-unchanged", relative)
        (self.git_root / relative).unlink()
        with self.assertRaisesRegex(RuntimeError, "regular file"):
            self.dependencies()

    def test_git_inventory_rejects_ignored_build_inputs_outside_the_commit(self):
        self.add_git()
        (self.git_root / ".git/info/exclude").write_text("/crates/private/src/ignored.rs\n")
        (self.git_root / "crates/private/src/ignored.rs").write_text("not committed")
        self.assertEqual(fixture_git(self.git_root, "status", "--porcelain=v1"), "")
        with self.assertRaisesRegex(RuntimeError, "uncommitted build inputs"):
            self.dependencies().provenance()

    def test_postbuild_provenance_rechecks_the_same_git_dependency_instance(self):
        self.add_git()
        dependencies = self.dependencies()
        dependencies.configure_remaps({}, sysroot=self.sysroot)
        fixture_git(self.git_root, "update-index", "--assume-unchanged", "crates/private/build.rs")
        (self.git_root / "crates/private/build.rs").write_text("changed after validation")
        with self.assertRaisesRegex(RuntimeError, "bytes differ"):
            FfiProduct(self.root, symbol_prefix="sample_").dependency_provenance(
                self.env, targets=TARGETS
            )

    def test_git_wrong_revision_is_rejected(self):
        self.add_git()
        fixture_git(self.git_root, "commit", "--quiet", "--allow-empty", "-m", "Another revision")
        with self.assertRaisesRegex(RuntimeError, "locked revision"):
            self.dependencies()

    def test_git_source_rejects_an_extra_fragment_delimiter_in_the_locked_identity(self):
        package = self.add_git()
        base, _, revision = package["source"].partition("#")
        invalid = f"{base}#extra#{revision}"
        package["source"] = self.locked[-1]["source"] = invalid
        with self.assertRaisesRegex(RuntimeError, "full immutable commit SHA"):
            self.dependencies().provenance()

    def test_lock_identity_drift_is_rejected(self):
        self.add_git()
        selected = self.locked[-1].copy()
        self.locked[-1]["source"] += "changed"
        with self.assertRaisesRegex(RuntimeError, "exact Cargo.lock"):
            self.dependencies().provenance()
        self.locked.extend((selected, selected))
        with self.assertRaisesRegex(RuntimeError, "unique Cargo.lock"):
            self.dependencies().configure_remaps({}, sysroot=self.sysroot)

    def test_external_path_patch_is_not_treated_as_a_workspace_dependency(self):
        package = copy.deepcopy(self.core)
        package.update(
            id="external-path",
            name="patched-dep",
            manifest_path=str(self.base / "external/Cargo.toml"),
        )
        self.descriptors[package["id"]] = package
        self.select(package)
        with self.assertRaisesRegex(RuntimeError, "External path patches"):
            self.dependencies().provenance()

    def test_remaps_preserve_rustflags_and_cover_private_git_registry_sysroot(self):
        self.add_git()
        dependencies = self.dependencies()
        published = dependencies.provenance()
        env = {"RUSTFLAGS": '-C debuginfo=1 --cfg feature="example"'}
        original = env["RUSTFLAGS"]
        self.calls.clear()
        self.registry_run.reset_mock()
        self.assertEqual(dependencies.configure_remaps(env, sysroot=self.sysroot), published)
        self.assertEqual(self.calls, [])
        self.registry_run.assert_not_called()
        flags = env["CARGO_ENCODED_RUSTFLAGS"].split("\x1f")
        self.assertEqual(flags[:3], ["-C", "debuginfo=1", "--cfg"])
        self.assertIn('feature="example"', flags)
        self.assertEqual(env["RUSTFLAGS"], original)
        for path in (
            self.root,
            self.sysroot,
            Path(self.registry["manifest_path"]).parent,
        ):
            self.assertTrue(
                any(flag.startswith("--remap-path-prefix=" + str(path) + "=") for flag in flags)
            )
        self.assertIn(f"--remap-path-prefix={self.git_root}=/cargo/git/{self.git_sha}", flags)
        dependencies.configure_remaps(env, sysroot=self.sysroot)
        self.assertEqual(env["CARGO_ENCODED_RUSTFLAGS"].split("\x1f"), flags)

    def test_encoded_flags_keep_precedence_over_plain_flags(self):
        dependencies = self.dependencies()
        env = {"CARGO_ENCODED_RUSTFLAGS": "-C\x1flto=thin", "RUSTFLAGS": "--unused-original"}
        dependencies.configure_remaps(env, sysroot=self.sysroot)
        self.assertTrue(env["CARGO_ENCODED_RUSTFLAGS"].startswith("-C\x1flto=thin\x1f"))
        self.assertEqual(env["RUSTFLAGS"], "--unused-original")
        env = {"CARGO_ENCODED_RUSTFLAGS": "", "RUSTFLAGS": "--unused-original"}
        dependencies.configure_remaps(env, sysroot=self.sysroot)
        self.assertNotIn("--unused-original", env["CARGO_ENCODED_RUSTFLAGS"])

    def test_scoped_notice_root_rejects_parent_paths_and_symlinked_ancestors(self):
        for path in ("../foreign", "/absolute", "ThirdParty/../foreign"):
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, "Unsafe relative"):
                cargo_module.notice_root(self.root, path)
        foreign = self.base / "foreign"
        foreign.mkdir()
        symlink_or_skip(self, self.root / "ThirdParty", foreign, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            cargo_module.notice_root(self.root, "ThirdParty/HostCore")
        self.assertEqual(list(foreign.iterdir()), [])

    def test_native_registry_capture_uses_verified_bytes_and_rechecks_offline(self):
        product = FfiProduct(self.root, symbol_prefix="sample_", notice_directory="legal/Scoped")
        notice = product.notice_root / "RegistryUpstream/vendor/LICENSE"
        notice.parent.mkdir(parents=True)
        notice.write_bytes(b"Original upstream text\r\n")
        index = product.notice_root / "registry-upstream-notices.json"
        index.write_bytes(b"original ownership index\n")
        retained = {
            path.relative_to(product.notice_root).as_posix(): path.read_bytes()
            for path in (notice, index)
        }
        generated = {
            "public-dep-1.2.3/LICENSE-MIT": b"Archive license\r\n",
            REGISTRY_NOTICE_INDEX: b"generated ownership index\n",
        }

        def replace_after_verification(root, crate, arguments, *, env, input, capture_output):
            request = json.loads(input)
            request["selections"] = request["selections"][:1]
            result = self.run_registry_helper(
                root,
                crate,
                arguments[:1],
                env=env,
                input=json.dumps(request).encode(),
                capture_output=capture_output,
            )
            response = json.loads(result.stdout)
            response["snapshot"] |= {
                "files": {name: data.hex() for name, data in generated.items()},
                "retained": {name: data.hex() for name, data in retained.items()},
            }
            notice.write_bytes(b"unverified replacement")
            index.write_bytes(b"unverified replacement")
            return subprocess.CompletedProcess(
                [], 0, stdout=json.dumps(response).encode(), stderr=b""
            )

        self.write_lock()
        environment = self.env | {
            "PATH": str(self.base / "host-tool-bin"),
            "CARGO_HOME": str(self.base / "host-cargo"),
            "RUSTC": "helper compiler",
            "CARGO_ENCODED_RUSTFLAGS": "product flags",
            "CARGO_REGISTRIES_CRATES_IO_TOKEN": "fixture credential",
            "HOST_TOOL_SETTING": "host-only",
        }
        product_env = self.env | {
            "RUSTC": "product compiler",
            "CARGO_ENCODED_RUSTFLAGS": "flags",
            "CARGO_REGISTRIES_CRATES_IO_TOKEN": "fixture credential",
        }
        self.registry_run.side_effect = replace_after_verification
        for offline in (False, True):
            for name, data in retained.items():
                (product.notice_root / name).write_bytes(data)
            _, snapshot = product.prepare_dependencies(
                product_env,
                targets=TARGETS,
                windows_target=TARGETS[2],
                notice_env=environment,
                offline=offline,
            )
            captured = product.capture_notices(snapshot, {})
            self.assertEqual(
                captured,
                {f"legal/Scoped/{name}": data for name, data in (generated | retained).items()},
            )

        online, offline = self.registry_run.call_args_list
        for call, build in zip((online, offline), self.registry_build.call_args_list, strict=True):
            self.assertEqual(
                call.args, (self.root, "cargo-registry", ["prepare-native", "legal/Scoped"])
            )
            request = json.loads(call.kwargs["input"])
            selection = {"roots": ["sample-ffi"], "targets": sorted(TARGETS)}
            self.assertEqual(request["selections"], [selection, selection])
            self.assertTrue(call.kwargs["capture_output"])
            helper_env = call.kwargs["env"]
            self.assertEqual(build.kwargs["env"], helper_env)
            self.assertEqual(helper_env["PATH"], environment["PATH"])
            self.assertEqual(helper_env["CARGO_HOME"], environment["CARGO_HOME"])
            self.assertEqual(helper_env["RUSTC"], "helper compiler")
            self.assertEqual(helper_env["RUSTUP_AUTO_INSTALL"], "0")
            self.assertEqual(helper_env["CARGO_ENCODED_RUSTFLAGS"], "")
            self.assertNotIn("CARGO_REGISTRIES_CRATES_IO_TOKEN", helper_env)
            cargo_metadata = request["cargo_metadata"]
            self.assertEqual(cargo_metadata["set"]["PATH"], product_env["PATH"])
            self.assertEqual(cargo_metadata["set"]["CARGO_HOME"], product_env["CARGO_HOME"])
            self.assertEqual(cargo_metadata["set"]["RUSTC"], "product compiler")
            self.assertEqual(cargo_metadata["set"]["CARGO_ENCODED_RUSTFLAGS"], "flags")
            self.assertNotIn("CARGO_REGISTRIES_CRATES_IO_TOKEN", cargo_metadata["set"])
            self.assertIn("HOST_TOOL_SETTING", cargo_metadata["remove"])
            self.assertIn("RUSTUP_AUTO_INSTALL", cargo_metadata["remove"])
        self.assertNotIn("CARGO_NET_OFFLINE", online.kwargs["env"])
        self.assertEqual(offline.kwargs["env"]["CARGO_NET_OFFLINE"], "true")
        self.assertFalse((product.notice_root / REGISTRY_NOTICE_INDEX).exists())
        combined = product.notices(captured)
        self.assertIn(retained["RegistryUpstream/vendor/LICENSE"], combined)
        self.assertNotIn(retained["registry-upstream-notices.json"], combined)
        self.assertNotIn(generated[REGISTRY_NOTICE_INDEX], combined)

    def test_native_registry_capture_rejects_failed_verification(self):
        self.registry_run.side_effect = None
        self.registry_run.return_value = subprocess.CompletedProcess(
            [], 1, stdout=b"partial output", stderr=b"Registry notices: missing license\n"
        )
        with self.assertRaisesRegex(RuntimeError, "Registry notices: missing license"):
            self.prepare(notices=(["sample-ffi"], TARGETS, "ThirdParty"))

    def test_command_failures_report_only_the_operation_and_safe_classification(self):
        private_argv = ["cargo", "fixture-private-argument"]
        private_streams = {"output": b"fixture-private-stdout", "stderr": b"fixture-private-stderr"}
        for failure, classification in (
            (subprocess.TimeoutExpired(private_argv, 120, **private_streams), "timed out"),
            (
                subprocess.CalledProcessError(128, private_argv, **private_streams),
                "exited with status 128",
            ),
            (
                FileNotFoundError(2, "fixture-private-launch-error", "fixture-private-path"),
                "could not start or communicate with the subprocess",
            ),
            (subprocess.SubprocessError("fixture-private-process-error"), "subprocess failed"),
        ):
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                self.subTest(classification=classification),
                patch.object(subprocess, "check_output", side_effect=failure) as command,
                redirect_stdout(stdout),
                redirect_stderr(stderr),
                self.assertRaises(RuntimeError) as error,
            ):
                cargo_module.locked_git_metadata(self.root, TARGETS[0], self.env)
            self.assertEqual(
                str(error.exception),
                "Offline Cargo dependency inspection failed (Cargo metadata): " + classification,
            )
            self.assertIsNone(error.exception.__cause__)
            self.assertIsNone(error.exception.__context__)
            self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
            command.assert_called_once()
            self.assertEqual(command.call_args.kwargs["cwd"], self.root)
            self.assertEqual(command.call_args.kwargs["timeout"], 120)
            self.assertEqual(command.call_args.kwargs["stderr"], subprocess.PIPE)

    def test_git_provenance_ignores_inherited_repository_overrides(self):
        self.add_git()
        dependencies = self.dependencies()
        original = dependencies.provenance()
        overrides = {
            "GIT_DIR": str(self.base / "unrelated checkout"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.bare",
            "GIT_CONFIG_VALUE_0": "true",
        }
        self.env.update(overrides)
        self.assertEqual(self.dependencies().provenance(), original)


class RuntimeRetentionCommandTests(unittest.TestCase):
    def test_cli_routes_the_selected_notice_directory_and_explicit_source_to_rust(self):
        from sdk_tooling.__main__ import _retain_rust_notices

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "sdk-tooling.toml").write_text(
                '[[native.artifacts]]\nid = "external"\nsymbol_prefix = "external_"\n'
                'notice_directory = "legal/External"\n'
                '[[native.artifacts]]\nid = "other"\nsymbol_prefix = "other_"\n'
            )
            source = Path("public-rust-source")
            args = argparse.Namespace(product="external", source=source)
            with (
                patch.dict(os.environ, {"SDK_TOOLING_RUST_NOTICE_SOURCE": "ignored"}),
                patch(
                    "sdk_tooling.cargo_tools.run", return_value=subprocess.CompletedProcess([], 7)
                ) as run,
            ):
                self.assertEqual(_retain_rust_notices(args, root=root), 7)
            self.assertEqual(
                run.call_args.args,
                (root, "rust-runtime", ["retain", "legal/External", source.absolute()]),
            )
            self.assertEqual(run.call_args.kwargs["env"]["RUSTUP_AUTO_INSTALL"], "0")


if __name__ == "__main__":
    unittest.main()
