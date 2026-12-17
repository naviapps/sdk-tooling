"""Offline fixtures: no Cargo builds, real Git commands or network access."""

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
from sdk_tooling import registry_sources, runtime_notices
from sdk_tooling.cargo import (
    REGISTRY_NOTICE_INDEX,
    CargoDependencies,
    registry_notice_files,
    retain_runtime_notices,
    runtime_notice_files,
    runtime_notice_files_with_compiler,
    runtime_notice_inputs,
)
from sdk_tooling.ffi import FfiProduct
from sdk_tooling.rust_tools import select_build_rustc
from tests.filesystem_fixtures import symlink_or_skip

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
    def test_registry_notice_collection_preserves_exact_bytes_without_writing(self):
        notices = self.dependencies().registry_notices()
        output = registry_notice_files(notices)
        self.assertEqual(set(output), {REGISTRY_NOTICE_INDEX, "public-dep-1.2.3/LICENSE-MIT"})
        original = b"Exact upstream license\n"
        self.assertEqual(output["public-dep-1.2.3/LICENSE-MIT"], original)
        expected_index = (
            "[\n"
            "  {\n"
            f'    "checksum": "{self.locked[-1]["checksum"]}",\n'
            '    "directory": "public-dep-1.2.3",\n'
            '    "files": {\n'
            f'      "LICENSE-MIT": "{sha(original)}"\n'
            "    },\n"
            f'    "source": "{SOURCE}"\n'
            "  }\n"
            "]\n"
        ).encode("utf-8")
        self.assertEqual(output[REGISTRY_NOTICE_INDEX], expected_index)
        self.assertFalse((self.root / "ThirdParty").exists())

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
            "PATH": "/fake/bin",
            "CARGO_HOME": str(self.cache.parent),
            "GH_TOKEN": "management-secret",
        }
        self.descriptors = {}
        self.locked = []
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
        self.git_root = None
        self.git_dirty = b""
        self.calls = []
        self.command_patch = patch.object(subprocess, "check_output", side_effect=self.command)
        self.command_patch.start()
        self.addCleanup(self.command_patch.stop)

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

    def registry_package(self, name, files=None, extra_member=None):
        directory = name + "-1.2.3"
        source = self.cache / "src/index-id" / directory
        archive = self.cache / "cache/index-id" / (directory + ".crate")
        source.mkdir(parents=True)
        archive.parent.mkdir(parents=True, exist_ok=True)
        files = files or {
            "Cargo.toml": f'[package]\nname = "{name}"\nversion = "1.2.3"\n'.encode(),
            "src/lib.rs": b"pub fn upstream() {}\n",
            "LICENSE-MIT": b"Exact upstream license\n",
        }
        with tarfile.open(archive, "w:gz") as packed:
            for relative, data in sorted(files.items()):
                member = tarfile.TarInfo(directory + "/" + relative)
                member.size = len(data)
                packed.addfile(member, io.BytesIO(data))
                path = source / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            if extra_member is not None:
                packed.addfile(extra_member)
        (source / ".cargo-checksum.json").write_text('{"files":{},"package":"editable"}')
        (source / ".cargo-ok").write_text("ok")
        package = {
            "id": SOURCE + "#" + name + "@1.2.3",
            "name": name,
            "version": "1.2.3",
            "manifest_path": str(source / "Cargo.toml"),
            "source": SOURCE,
            "targets": [],
        }
        self.descriptors[package["id"]] = package
        self.locked.append(
            {
                "name": name,
                "version": "1.2.3",
                "source": SOURCE,
                "checksum": sha(archive.read_bytes()),
            }
        )
        return package

    def add_git(self, *, root_crate=False):
        self.git_root = self.base / "private checkout"
        crate = self.git_root if root_crate else self.git_root / "crates/private"
        (crate / "src").mkdir(parents=True)
        if not root_crate:
            (self.git_root / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/private"]\n')
        (crate / "Cargo.toml").write_text('[package]\nname = "private-dep"\nversion = "0.3.0"\n')
        (crate / "src/lib.rs").write_text("pub fn private_source() {}\n")
        (crate / "build.rs").write_text("fn main() {}\n")
        self.git_sha = "a" * 40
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
        self.refresh_git_tree()
        return package

    def refresh_git_tree(self):
        entries = []
        for path in sorted(self.git_root.rglob("*")):
            if path.is_symlink() or path.is_file():
                data = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
                mode = b"120000" if path.is_symlink() else b"100644"
                blob = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
                entries.append(
                    mode
                    + b" blob "
                    + blob.encode()
                    + b"\t"
                    + path.relative_to(self.git_root).as_posix().encode()
                )
        self.git_tree = b"\0".join(entries) + b"\0"

    def command(self, arguments, **options):
        self.calls.append((arguments, options))
        self.assertNotIn("GH_TOKEN", options["env"])
        self.assertEqual(options["env"]["CARGO_NET_OFFLINE"], "true")
        if arguments[0] == "cargo":
            self.assertEqual(
                arguments[1:7],
                ["metadata", "--locked", "--offline", "--format-version", "1", "--filter-platform"],
            )
            target = arguments[-1]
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
        if arguments[0] == "git":
            inspection = list(registry_sources._GIT_INSPECTION_OPTIONS)
            if arguments[1 : 1 + len(inspection)] == inspection:
                arguments = ["git", *arguments[1 + len(inspection) :]]
            if arguments[1:4] == ["rev-parse", "--show-toplevel", "--verify"] and arguments[-1] in (
                "HEAD",
                "HEAD^{commit}",
            ):
                return f"{self.git_root}\n{self.git_sha}\n".encode()
            if arguments[1] == "status":
                return self.git_dirty
            if arguments[1:3] == ["--literal-pathspecs", "ls-tree"]:
                self.assertEqual(arguments[3:6], ["-rz", "--full-tree", self.git_sha])
                return self.git_tree
        self.fail("Unexpected native command in fixture: " + repr(arguments))

    def write_lock(self):
        sections = []
        for item in self.locked:
            sections.append(
                "[[package]]\n"
                + "\n".join(key + " = " + json.dumps(value) for key, value in item.items())
            )
        (self.root / "Cargo.lock").write_text("version = 4\n\n" + "\n\n".join(sections))

    def dependencies(self, targets=TARGETS, *, archive_index=None):
        self.write_lock()
        return CargoDependencies(
            self.root, ["sample-ffi"], targets, self.env, archive_index=archive_index
        )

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
        self.assertEqual(len(self.calls), 3)
        records = dependencies.provenance()["packages"]
        self.assertEqual(
            next(p for p in records if p["name"] == "windows-dep")["features"],
            {TARGETS[2]: ["selected"]},
        )

    def test_metadata_from_a_caller_runner_still_requires_the_expected_workspace(self):
        metadata = {"workspace_root": str(self.root)}
        read = Mock(side_effect=lambda _: json.dumps(metadata).encode())
        self.assertEqual(
            registry_sources.locked_metadata(self.root, TARGETS[0], self.env, read=read), metadata
        )
        read.assert_called_once_with(
            [
                "cargo",
                "metadata",
                "--locked",
                "--offline",
                "--format-version",
                "1",
                "--filter-platform",
                TARGETS[0],
            ]
        )
        metadata["workspace_root"] = str(self.base)
        with self.assertRaisesRegex(RuntimeError, "different workspace root"):
            registry_sources.locked_metadata(self.root, TARGETS[0], self.env, read=read)

    def test_build_preparation_shares_metadata_without_merging_notice_and_compile_graphs(self):
        other = self.workspace("other-ffi", "other")
        extra = self.registry_package("other-only")
        self.edges[TARGETS[2]][other["id"]] = [(extra["id"], None)]
        self.write_lock()
        product = FfiProduct(
            self.root, symbol_prefix="sample_", notice_packages=("sample-ffi", "other-ffi")
        )
        archive_index = registry_sources.RegistryArchiveIndex()
        archive_reads = self.enterContext(
            patch.object(
                registry_sources,
                "_index_verified_archive",
                wraps=registry_sources._index_verified_archive,
            )
        )
        tree_reads = self.enterContext(
            patch.object(registry_sources, "_tree_hashes", wraps=registry_sources._tree_hashes)
        )
        dependencies, notices = product.prepare_dependencies(
            self.env, targets=TARGETS[:2], windows_target=TARGETS[2], archive_index=archive_index
        )
        self.assertCountEqual([args[-1] for args, _ in self.calls], TARGETS)
        registry_inputs = registry_sources.RegistryInputs(archive_index)
        snapshot = notices.registry_notices(registry_inputs=registry_inputs)
        self.assertIn("other-only-1.2.3", snapshot)
        self.assertFalse((self.root / "ThirdParty").exists())
        receipt = dependencies.configure_remaps(
            self.env.copy(), sysroot=self.sysroot, registry_inputs=registry_inputs
        )
        self.assertCountEqual(
            [call.args[0].name for call in tree_reads.call_args_list],
            ["public-dep-1.2.3", "other-only-1.2.3"],
        )
        self.assertEqual(receipt["roots"], ["sample-ffi"])
        self.assertEqual(receipt["targets"], sorted(TARGETS[:2]))
        self.assertEqual(
            {p["name"] for p in receipt["packages"]}, {"sample-core", "sample-ffi", "public-dep"}
        )

        self.select(other, target=TARGETS[0])
        original_env = self.env.copy()
        prepublication_calls = len(self.calls)
        tree_reads.reset_mock()
        current = product.dependency_provenance(
            self.env, targets=TARGETS[:2], registry_inputs=registry_inputs
        )
        self.assertEqual(notices.registry_notices(registry_inputs=registry_inputs), snapshot)
        tree_reads.assert_not_called()
        registry_inputs.reverify()
        self.assertCountEqual(
            [call.args[0].name for call in tree_reads.call_args_list],
            ["public-dep-1.2.3", "other-only-1.2.3"],
        )
        self.assertIn("other-ffi", {p["name"] for p in current["packages"]})
        self.assertEqual(
            [args[-1] for args, _ in self.calls[prepublication_calls:]], sorted(TARGETS[:2])
        )
        self.assertEqual(self.env, original_env)
        self.assertCountEqual(
            [call.args[1] for call in archive_reads.call_args_list],
            ["public-dep-1.2.3", "other-only-1.2.3"],
        )
        source = Path(self.registry["manifest_path"]).parent / "src/lib.rs"
        source.write_bytes(source.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "verified locked archive"):
            registry_inputs.reverify()
        for check in (dependencies.provenance, notices.registry_notices):
            with self.assertRaisesRegex(RuntimeError, "verified locked archive"):
                check()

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
        self.assertNotEqual(provenance, dependencies.provenance())

    def test_workspace_records_leave_production_rust_inputs_to_compiler_dep_info(self):
        dependencies = self.dependencies()
        before = dependencies.provenance()
        core = next(p for p in before["packages"] if p["name"] == "sample-core")
        self.assertEqual(set(core["inputs"]), {"Cargo.toml", "crates/core/Cargo.toml"})
        (self.root / "crates/core/src/tests.rs").write_text("#[test] fn test_only() {}\n")
        self.assertEqual(before, dependencies.provenance())
        # Actual production .rs fingerprints also belong to NativeBuilder's
        # compiler dep-info, not this Cargo metadata record.
        (self.root / "crates/core/src/lib.rs").write_text("pub fn production_edit() {}\n")
        self.assertEqual(before, dependencies.provenance())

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
        self.assertNotEqual(before, dependencies.provenance())

    def test_disabled_workspace_build_script_is_not_a_build_input(self):
        manifest = self.root / "crates/core/Cargo.toml"
        manifest.write_text(manifest.read_text() + "build = false\n")
        script = manifest.parent / "build.rs"
        script.write_text("unused build script")
        dependencies = self.dependencies()
        before = dependencies.provenance()
        script.write_text("unused edit")
        self.assertEqual(before, dependencies.provenance())

    def test_workspace_build_script_cannot_escape(self):
        outside = self.base / "outside-build.rs"
        outside.write_text("fn main() {}\n")
        self.core["targets"] = [{"kind": ["custom-build"], "src_path": str(outside)}]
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

    def test_archive_checksum_is_authoritative_over_editable_cache_manifest(self):
        dependencies = self.dependencies()
        archive = self.cache / "cache/index-id/public-dep-1.2.3.crate"
        archive.write_bytes(archive.read_bytes() + b"changed")
        with self.assertRaisesRegex(RuntimeError, "locked checksum"):
            dependencies.provenance()

    def test_registry_reverification_checks_original_archive_and_expanded_tree(self):
        crate = Path(self.registry["manifest_path"]).parent
        archive = self.cache / "cache/index-id/public-dep-1.2.3.crate"
        contents = archive.read_bytes()
        registry, manifest = registry_sources.inspect_registry_source(
            crate, "public-dep", "1.2.3", sha(contents)
        )
        self.assertEqual(manifest["name"], "public-dep")
        self.assertEqual(registry.archive, archive)
        registry.reverify()

        source = crate / "src/lib.rs"
        source_contents = source.read_bytes()
        source.write_bytes(source_contents + b"changed")
        with self.assertRaisesRegex(ValueError, "verified locked archive"):
            registry.reverify()
        source.write_bytes(source_contents)

        archive.write_bytes(contents + b"changed")
        with self.assertRaisesRegex(ValueError, "locked checksum"):
            registry.reverify()

    def test_cached_archive_index_rereads_archive_and_tree_and_does_not_expose_cached_data(self):
        crate = Path(self.registry["manifest_path"]).parent
        archive = self.cache / "cache/index-id/public-dep-1.2.3.crate"
        contents = archive.read_bytes()
        checksum = sha(contents)
        archive_index = registry_sources.RegistryArchiveIndex()

        def inspect():
            inputs = registry_sources.RegistryInputs(archive_index)
            return inputs.inspect(self.registry, {"checksum": checksum})

        with patch.object(registry_sources.tarfile, "open", wraps=tarfile.open) as unpack:
            registry, manifest = inspect()
            expected = registry.files.copy()
            registry.files.clear()
            manifest.clear()
            registry, manifest = inspect()
            self.assertEqual(registry.files, expected)
            self.assertEqual(manifest["name"], "public-dep")
            unpack.assert_called_once()

        archive.write_bytes(contents + b"changed")
        with self.assertRaisesRegex(ValueError, "locked checksum"):
            inspect()
        archive.write_bytes(contents)

        source = crate / "src/lib.rs"
        source.write_bytes(source.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "verified locked archive"):
            inspect()

    def test_held_registry_inputs_reuse_inspection_and_recheck_changed_bytes(self):
        inputs = registry_sources.RegistryInputs()
        lock = self.locked[-1]
        with patch.object(
            registry_sources,
            "inspect_registry_source",
            wraps=registry_sources.inspect_registry_source,
        ) as inspect:
            registry, _ = inputs.inspect(self.registry, lock)
            self.assertIs(inputs.inspect(self.registry, lock)[0], registry)
            inspect.assert_called_once()
        inputs.reverify()
        (registry.crate / "src/lib.rs").write_bytes(b"changed source\n")
        with self.assertRaisesRegex(ValueError, "verified locked archive"):
            inputs.reverify()

    def test_held_registry_inputs_reject_alias_retargeted_to_identical_cache(self):
        cargo_home = self.cache.parent
        alias = self.base / "alias"
        symlink_or_skip(self, alias, cargo_home, target_is_directory=True)
        manifest = Path(self.registry["manifest_path"]).relative_to(cargo_home)
        aliased_package = self.registry | {"manifest_path": str(alias / manifest)}
        inputs = registry_sources.RegistryInputs()
        inputs.inspect(aliased_package, self.locked[-1])
        inputs.reverify()

        replacement = self.base / "replacement"
        shutil.copytree(cargo_home, replacement)
        alias.unlink()
        symlink_or_skip(self, alias, replacement, target_is_directory=True)
        self.assertEqual((alias / manifest).resolve(strict=True), replacement / manifest)
        with self.assertRaisesRegex(ValueError, "source path changed"):
            inputs.inspect(aliased_package, self.locked[-1])
        with self.assertRaisesRegex(ValueError, "source path changed"):
            inputs.reverify()

    def test_registry_notice_selection_can_include_nested_archive_files(self):
        package = self.registry_package(
            "vendored-dep",
            files={
                "Cargo.toml": (
                    b'[package]\nname = "vendored-dep"\nversion = "1.2.3"\n'
                    b'license-file = "legal/terms.txt"\n'
                ),
                "LICENCE": b"Package licence\r\n",
                "LICENSE": b"Package license\r\n",
                "legal/terms.txt": b"Declared license\n",
                "src/vendor/Copying.third-party": b"Vendored license\r\n",
                "src/vendor/NOTICE": b"Vendored notice\n",
                "src/vendor/COPYRIGHT": b"Vendored copyright\n",
                "src/vendor/library.rs": b"Upstream source\n",
            },
        )
        crate = Path(package["manifest_path"]).parent
        self.write_lock()
        locked = registry_sources.lock_index((self.root / "Cargo.lock").read_bytes())
        inputs = registry_sources.RegistryInputs()
        registry, files = inputs.notices(package, locked)
        self.assertEqual(registry.checksum, self.locked[-1]["checksum"])
        self.assertEqual(
            files,
            {
                "LICENCE": b"Package licence\r\n",
                "LICENSE": b"Package license\r\n",
                "legal/terms.txt": b"Declared license\n",
            },
        )
        self.assertEqual(
            inputs.notices(package, locked, include_nested=True)[1],
            {
                "LICENCE": b"Package licence\r\n",
                "LICENSE": b"Package license\r\n",
                "legal/terms.txt": b"Declared license\n",
                "src/vendor/Copying.third-party": b"Vendored license\r\n",
                "src/vendor/NOTICE": b"Vendored notice\n",
                "src/vendor/COPYRIGHT": b"Vendored copyright\n",
            },
        )
        with self.assertRaisesRegex(RuntimeError, "no exact Cargo.lock identity"):
            inputs.notices(package | {"source": "registry+https://example.com/index"}, locked)
        (crate / "src/vendor/NOTICE").write_bytes(b"Changed after archive inspection")
        with self.assertRaisesRegex(ValueError, "verified locked archive"):
            inputs.notices(package, locked, include_nested=True)

    def test_registry_notices_require_a_locked_checksum_before_inspection(self):
        self.locked[-1].pop("checksum")
        self.write_lock()
        locked = registry_sources.lock_index((self.root / "Cargo.lock").read_bytes())
        inputs = registry_sources.RegistryInputs()
        with patch.object(inputs, "inspect") as inspect:
            with self.assertRaisesRegex(ValueError, "Missing locked checksum.*public-dep"):
                inputs.notices(self.registry, locked)
            inspect.assert_not_called()

    def test_recursive_sqlite_notices_preserve_original_at_generated_notice_path(self):
        header = b"/* The author disclaims copyright. */\n#include <header.h>\n"
        disclaimer = b"/* The author disclaims copyright. */\n"
        notice = "sqlite3/NOTICE.txt"
        files = {"sqlite3/sqlite3.h": header, notice: b"Upstream notice\r\n"}
        digests = {name: sha(data) for name, data in files.items()}
        package = {"name": "libsqlite3-sys"}
        self.assertEqual(
            registry_sources.select_notices(digests, package, files.__getitem__),
            {notice: disclaimer},
        )
        self.assertEqual(
            registry_sources.select_notices(
                digests, package, files.__getitem__, include_nested=True
            ),
            {notice: files[notice]},
        )

    def test_registry_cache_accepts_cargo_home_alias_but_rejects_source_and_archive_links(self):
        crate = Path(self.registry["manifest_path"]).parent
        archive = self.cache / "cache/index-id/public-dep-1.2.3.crate"
        cache_alias = self.base / "alias"
        symlink_or_skip(self, cache_alias, self.cache.parent, target_is_directory=True)
        aliased_crate = cache_alias / crate.relative_to(self.cache.parent)
        checksum = sha(archive.read_bytes())
        registry, _ = registry_sources.inspect_registry_source(
            aliased_crate, "public-dep", "1.2.3", checksum
        )
        self.assertEqual((registry.crate, registry.archive), (crate, archive))

        outside = self.base / "source"
        crate.rename(outside)
        symlink_or_skip(self, crate, outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "directory must not be a link"):
            registry.reverify()
        crate.unlink()
        outside.rename(crate)

        outside = self.base / "archive"
        archive.rename(outside)
        symlink_or_skip(self, archive, outside)
        with self.assertRaisesRegex(ValueError, "regular file without links"):
            registry.reverify()

    def test_changed_cached_source_bytes_are_rejected(self):
        dependencies = self.dependencies()
        (Path(self.registry["manifest_path"]).parent / "src/lib.rs").write_text("changed")
        with self.assertRaisesRegex(RuntimeError, "verified locked archive"):
            dependencies.provenance()

    def test_missing_archive_source_file_is_rejected(self):
        dependencies = self.dependencies()
        (Path(self.registry["manifest_path"]).parent / "LICENSE-MIT").unlink()
        with self.assertRaisesRegex(RuntimeError, "verified locked archive"):
            dependencies.provenance()

    def test_extra_cached_build_source_is_rejected(self):
        dependencies = self.dependencies()
        (Path(self.registry["manifest_path"]).parent / "build.rs").write_text("fn main() {}")
        with self.assertRaisesRegex(RuntimeError, "verified locked archive"):
            dependencies.provenance()

    def test_registry_notices_reject_archive_traversal(self):
        for index, suffix in enumerate(("../../escape", "./alias", "nested//alias")):
            with self.subTest(suffix=suffix):
                name = f"unsafe-dep-{index}"
                member = tarfile.TarInfo(f"{name}-1.2.3/{suffix}")
                malicious = self.registry_package(name, extra_member=member)
                self.select(malicious)
                with self.assertRaisesRegex(RuntimeError, "Unsafe relative"):
                    self.dependencies().registry_notices()
        self.assertFalse((self.root / "ThirdParty").exists())

    def test_archive_links_are_rejected(self):
        member = tarfile.TarInfo("linked-dep-1.2.3/alias")
        member.type, member.linkname = tarfile.SYMTYPE, "LICENSE-MIT"
        malicious = self.registry_package("linked-dep", extra_member=member)
        self.select(malicious)
        with self.assertRaisesRegex(RuntimeError, "link or unsupported"):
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
        self.git_sha = "b" * 40
        with (
            patch.object(subprocess, "check_output", side_effect=self.command),
            self.assertRaisesRegex(ValueError, "checkout for private-dep differs"),
        ):
            cargo_module.locked_git_checkouts(
                self.root, checkout, target=TARGETS[0], environment=self.env
            )

    def test_locked_git_checkout_resolves_nested_manifest_within_reported_root(self):
        self.add_git()
        url = "https://github.com/naviapps/LicenseKit.git"
        checkout = {"private-dep": {"git": url, "rev": self.git_sha}}
        self.write_lock()
        self.git_dirty = b" M crates/private/src/lib.rs\0"
        with patch.object(subprocess, "check_output", side_effect=self.command):
            self.assertEqual(
                cargo_module.locked_git_checkouts(
                    self.root, checkout, target=TARGETS[0], environment=self.env
                ),
                {url: self.git_root},
            )
            self.git_root = self.root  # The reported checkout does not contain the cached crate.
            with self.assertRaisesRegex(ValueError, "manifest is outside its checkout"):
                cargo_module.locked_git_checkouts(
                    self.root, checkout, target=TARGETS[0], environment=self.env
                )

    def test_git_requires_exact_lock_identity_clean_head_and_source_bytes(self):
        self.add_git()
        dependencies = self.dependencies(archive_index=registry_sources.RegistryArchiveIndex())
        provenance = dependencies.provenance()
        private = next(p for p in provenance["packages"] if p["name"] == "private-dep")
        self.assertIn("Cargo.toml", private["inputs"])
        self.assertIn("crates/private/build.rs", private["inputs"])
        self.assertNotIn(str(self.base), json.dumps(private))
        self.git_dirty = b" M crates/private/src/lib.rs\0"
        with self.assertRaisesRegex(RuntimeError, "must be clean"):
            dependencies.provenance()

    def test_git_unreported_dirty_bytes_are_compared_to_commit_objects(self):
        self.add_git()
        dependencies = self.dependencies()
        (self.git_root / "crates/private/src/lib.rs").write_text("edited but status omitted it")
        with self.assertRaisesRegex(RuntimeError, "bytes differ"):
            dependencies.provenance()

    def assert_git_cargo_marker_preserves_source_inventory(self, *, root_crate):
        self.add_git(root_crate=root_crate)
        dependencies = self.dependencies()
        before = dependencies.provenance()
        (self.git_root / ".cargo-ok").write_bytes(b"ok")
        self.git_dirty = b"?? .cargo-ok\0"
        self.assertEqual(dependencies.provenance(), before)
        self.assertTrue(
            any(
                arguments
                == [
                    "git",
                    *registry_sources._GIT_INSPECTION_OPTIONS,
                    "status",
                    "--porcelain=v1",
                    "--untracked-files=all",
                    "-z",
                ]
                for arguments, _ in self.calls
            )
        )

    def test_git_subcrate_accepts_only_cargo_root_marker_without_new_source_inputs(self):
        self.assert_git_cargo_marker_preserves_source_inventory(root_crate=False)

    def test_git_root_crate_accepts_only_cargo_root_marker_without_new_source_inputs(self):
        self.assert_git_cargo_marker_preserves_source_inventory(root_crate=True)

    def test_git_other_untracked_or_modified_paths_are_not_cargo_markers(self):
        self.add_git()
        dependencies = self.dependencies()
        for report in (
            b"?? other-untracked\0",
            b"?? .cargo-ok\0?? other-untracked\0",
            b"?? crates/private/.cargo-ok\0",
            b" M .cargo-ok\0",
        ):
            with self.subTest(report=report):
                self.git_dirty = report
                with self.assertRaisesRegex(RuntimeError, "must be clean"):
                    dependencies.provenance()

    def test_git_cargo_root_marker_does_not_hide_dirty_source(self):
        self.add_git()
        dependencies = self.dependencies()
        (self.git_root / ".cargo-ok").write_bytes(b"ok")
        (self.git_root / "crates/private/src/lib.rs").write_bytes(b"changed source\n")
        self.git_dirty = b"?? .cargo-ok\0 M crates/private/src/lib.rs\0"
        with self.assertRaisesRegex(RuntimeError, "must be clean"):
            dependencies.provenance()

    def test_git_dependency_ignores_tracked_framework_symlinks_and_unrelated_sdk_files(self):
        self.add_git()
        framework = (
            self.git_root
            / "Artifacts/CLicenseKit.xcframework/macos-arm64_x86_64/CLicenseKit.framework"
        )
        (framework / "Versions/A/Headers").mkdir(parents=True)
        (framework / "Versions/A/Headers/license.h").write_text("// prebuilt framework header\n")
        (framework / "Versions/A/CLicenseKit").write_bytes(b"prebuilt Mach-O fixture")
        unrelated = self.git_root / "crates/unrelated/src/lib.rs"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_text("// independent SDK crate\n")
        self.refresh_git_tree()
        dependencies = self.dependencies()
        read = cargo_module._read

        def selected_reads_only(path):
            if "Artifacts" in path.parts or "unrelated" in path.parts:
                raise AssertionError("Unselected SDK source/artifact was read")
            return read(path)

        with patch("sdk_tooling.cargo._read", side_effect=selected_reads_only):
            result = dependencies.provenance()
        private = next(p for p in result["packages"] if p["name"] == "private-dep")
        self.assertIn("crates/private/src/lib.rs", private["inputs"])
        self.assertIn("Cargo.toml", private["inputs"])
        self.assertFalse(
            any("Artifacts" in path or "unrelated" in path for path in private["inputs"])
        )
        with self.subTest(fixture="tracked framework symlinks"):
            symlink_or_skip(self, framework / "Versions/Current", "A", target_is_directory=True)
            symlink_or_skip(
                self, framework / "Headers", "Versions/Current/Headers", target_is_directory=True
            )
            symlink_or_skip(self, framework / "CLicenseKit", "Versions/Current/CLicenseKit")
            self.refresh_git_tree()
            with patch("sdk_tooling.cargo._read", side_effect=selected_reads_only):
                self.assertEqual(dependencies.provenance(), result)

    def test_git_selected_source_symlink_is_rejected_without_following_its_target(self):
        self.add_git()
        outside = self.base / "outside.rs"
        outside.write_text("private outside bytes")
        path = self.git_root / "crates/private/src/lib.rs"
        path.unlink()
        symlink_or_skip(self, path, outside)
        self.refresh_git_tree()
        with self.assertRaisesRegex(RuntimeError, "link|regular file"):
            self.dependencies().provenance()

    def test_git_selected_source_directory_link_is_rejected(self):
        self.add_git()
        outside = self.base / "outside-source"
        outside.mkdir()
        (outside / "other.rs").write_text("outside")
        symlink_or_skip(
            self, self.git_root / "crates/private/src/alias", outside, target_is_directory=True
        )
        self.refresh_git_tree()
        with self.assertRaisesRegex(RuntimeError, "contains a link"):
            self.dependencies().provenance()

    def test_git_missing_tracked_selected_source_cannot_pass_as_a_smaller_inventory(self):
        self.add_git()
        dependencies = self.dependencies()
        dependencies.provenance()
        (self.git_root / "crates/private/src/lib.rs").unlink()
        with self.assertRaisesRegex(RuntimeError, "regular file"):
            dependencies.provenance()

    def test_git_inventory_rejects_ignored_build_inputs_outside_the_commit(self):
        self.add_git()
        (self.git_root / "crates/private/src/ignored.rs").write_text("not committed")
        with self.assertRaisesRegex(RuntimeError, "uncommitted build inputs"):
            self.dependencies().provenance()

    def test_postbuild_provenance_rechecks_the_same_git_dependency_instance(self):
        self.add_git()
        dependencies = self.dependencies()
        dependencies.configure_remaps({}, sysroot=self.sysroot)
        (self.git_root / "crates/private/build.rs").write_text("changed after validation")
        with self.assertRaisesRegex(RuntimeError, "bytes differ"):
            dependencies.provenance()

    def test_git_wrong_revision_is_rejected(self):
        self.add_git()
        dependencies = self.dependencies()
        self.git_sha = "b" * 40
        with self.assertRaisesRegex(RuntimeError, "locked revision"):
            dependencies.provenance()

    def test_lock_identity_drift_is_rejected(self):
        self.add_git()
        selected = self.locked[-1].copy()
        self.locked[-1]["source"] += "changed"
        with self.assertRaisesRegex(RuntimeError, "exact Cargo.lock"):
            self.dependencies().provenance()
        self.locked.extend((selected, selected))
        with self.assertRaisesRegex(RuntimeError, "exact Cargo.lock"):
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
        with patch.object(cargo_module, "_read", wraps=cargo_module._read) as read:
            self.assertEqual(dependencies.configure_remaps(env, sysroot=self.sysroot), published)
        self.assertEqual(
            sum(call.args[0] == self.root / "Cargo.lock" for call in read.call_args_list), 1
        )
        git_commands = [args for args, _ in self.calls if args[0] == "git"]
        self.assertEqual(len(git_commands), len(self.calls))
        self.assertEqual(len(git_commands), 3)
        prefix = ["git", *registry_sources._GIT_INSPECTION_OPTIONS]
        self.assertTrue(all(args[: len(prefix)] == prefix for args in git_commands))
        self.assertEqual(git_commands[0][len(prefix)], "rev-parse")
        self.assertEqual(git_commands[1][len(prefix)], "status")
        self.assertEqual(
            git_commands[2][len(prefix) : len(prefix) + 2], ["--literal-pathspecs", "ls-tree"]
        )
        flags = env["CARGO_ENCODED_RUSTFLAGS"].split("\x1f")
        self.assertEqual(flags[:3], ["-C", "debuginfo=1", "--cfg"])
        self.assertIn('feature="example"', flags)
        self.assertEqual(env["RUSTFLAGS"], original)
        for path in (
            self.root,
            self.sysroot,
            self.git_root,
            Path(self.registry["manifest_path"]).parent,
        ):
            self.assertTrue(
                any(flag.startswith("--remap-path-prefix=" + str(path) + "=") for flag in flags)
            )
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
                self.dependencies().registry_notices(notice_directory=path)
        foreign = self.base / "foreign"
        foreign.mkdir()
        symlink_or_skip(self, self.root / "ThirdParty", foreign, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            self.dependencies().registry_notices(notice_directory="ThirdParty/HostCore")
        self.assertEqual(list(foreign.iterdir()), [])

    def upstream_notice_fixture(self, *, extra_files=None, dirty=False):
        revision = "a" * 40
        package = self.registry_package(
            "upstream-dep",
            {
                "Cargo.toml": b'[package]\nname = "upstream-dep"\nversion = "1.2.3"\n',
                ".cargo_vcs_info.json": json.dumps(
                    {"git": {"sha1": revision, "dirty": dirty}}
                ).encode(),
                **(extra_files or {}),
            },
        )
        self.select(package)
        directory = self.root / "ThirdParty/RegistryUpstream"
        notice = directory / "upstream-dep/LICENSE.md"
        notice.parent.mkdir(parents=True)
        notice.write_bytes(b"Original upstream text\r\n")
        index = directory.parent / "registry-upstream-notices.json"
        record = {
            "source": SOURCE,
            "checksum": self.locked[-1]["checksum"],
            "gitSha": revision,
            "files": {notice.relative_to(directory).as_posix(): sha(notice.read_bytes())},
        }
        index.write_text(json.dumps({"upstream-dep-1.2.3": record}))
        return package, notice, index, record

    def test_registry_upstream_original_is_verified_without_becoming_a_generated_file(self):
        _, notice, index, _ = self.upstream_notice_fixture()
        original = notice.read_bytes(), index.read_bytes()
        records = self.dependencies().registry_notices()
        self.assertEqual(set(records), {"public-dep-1.2.3"})
        self.assertEqual((notice.read_bytes(), index.read_bytes()), original)
        self.assertFalse((index.parent / "upstream-dep-1.2.3").exists())

    def test_product_captures_the_verified_upstream_original_and_index(self):
        _, notice, index, _ = self.upstream_notice_fixture()
        paths = (notice, index)
        expected = {path.relative_to(self.root).as_posix(): path.read_bytes() for path in paths}
        product = FfiProduct(self.root, symbol_prefix="sample_")
        dependencies = self.dependencies()
        verify = cargo_module._verify_upstream_notice

        def replace_after_verification(*args):
            verify(*args)
            for path in paths:
                path.write_bytes(b"unverified replacement")

        with patch.object(cargo_module, "_verify_upstream_notice", replace_after_verification):
            captured = product.capture_notices(dependencies, {})

        self.assertEqual({name: captured[name] for name in expected}, expected)

    def test_registry_upstream_original_requires_exact_package_pin_and_archive_revision(self):
        _, notice, index, record = self.upstream_notice_fixture()
        dependencies = self.dependencies()
        for field, value, diagnostic in (
            ("source", "registry+https://example.com/index", "locked crate"),
            ("checksum", "b" * 64, "locked crate"),
            ("gitSha", "b" * 40, "archive Git revision"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, diagnostic):
                index.write_text(json.dumps({"upstream-dep-1.2.3": record | {field: value}}))
                dependencies.registry_notices()
        index.write_text(json.dumps({"unselected-crate-1.2.3": record}))
        with self.assertRaisesRegex(
            RuntimeError, "Missing upstream license notices for upstream-dep"
        ):
            dependencies.registry_notices()
        self.assertFalse((index.parent / "registry-notices.json").exists())
        self.assertEqual(notice.read_bytes(), b"Original upstream text\r\n")

    def test_registry_upstream_original_rejects_unowned_or_changed_retained_files(self):
        _, notice, index, record = self.upstream_notice_fixture()
        dependencies = self.dependencies()
        extra = notice.with_name("extra")
        extra.mkdir()
        with self.assertRaisesRegex(RuntimeError, "owned paths or hashes"):
            dependencies.registry_notices()
        extra.rmdir()
        extra.write_text("unowned original")
        with self.assertRaisesRegex(RuntimeError, "owned paths or hashes"):
            dependencies.registry_notices()
        extra.unlink()
        notice.write_text("modified original")
        with self.assertRaisesRegex(RuntimeError, "owned paths or hashes"):
            dependencies.registry_notices()
        index.write_text(
            json.dumps({"upstream-dep-1.2.3": record | {"files": {"../LICENSE": "a" * 64}}})
        )
        with self.assertRaisesRegex(RuntimeError, "Unsafe relative"):
            dependencies.registry_notices()
        self.assertFalse((index.parent / "registry-notices.json").exists())

    def test_registry_upstream_original_cannot_replace_archive_notice(self):
        self.upstream_notice_fixture(extra_files={"LICENSE-MIT": b"Original packaged license"})
        with self.assertRaisesRegex(RuntimeError, "archive already contains license notices"):
            self.dependencies().registry_notices()

    def test_registry_upstream_original_cannot_replace_empty_archive_notice(self):
        self.upstream_notice_fixture(extra_files={"LICENSE-MIT": b""})
        with self.assertRaisesRegex(RuntimeError, "Missing upstream license notices"):
            self.dependencies().registry_notices()

    def test_registry_upstream_original_rejects_dirty_archive_git_provenance(self):
        self.upstream_notice_fixture(dirty=True)
        with self.assertRaisesRegex(RuntimeError, "archive Git revision"):
            self.dependencies().registry_notices()

    def test_registry_upstream_original_rejects_linked_files(self):
        _, notice, _, _ = self.upstream_notice_fixture()
        outside = self.base / "LICENSE.md"
        notice.rename(outside)
        symlink_or_skip(self, notice, outside)
        with self.assertRaisesRegex(RuntimeError, "must be a regular file"):
            self.dependencies().registry_notices()

    def test_registry_upstream_original_rejects_git_metadata_changed_after_archive_verification(
        self,
    ):
        package, _, _, _ = self.upstream_notice_fixture()
        crate = Path(package["manifest_path"]).parent
        tree_hashes = registry_sources._tree_hashes

        def replace_metadata(root):
            digests = tree_hashes(root)
            if root == crate:
                (crate / ".cargo_vcs_info.json").write_text("{}")
            return digests

        dependencies = self.dependencies(archive_index=registry_sources.RegistryArchiveIndex())
        dependencies.provenance()
        with (
            patch.object(registry_sources, "_tree_hashes", side_effect=replace_metadata),
            self.assertRaisesRegex(
                RuntimeError, "Git provenance differs from its verified locked archive"
            ),
        ):
            dependencies.registry_notices()

    def test_registry_notice_files_preserve_the_sqlite_disclaimer_and_nested_license(self):
        disclaimer = b"/* SQLite author disclaims copyright.\r\n * Original bytes. */"
        files = {
            "Cargo.toml": b'[package]\nname = "libsqlite3-sys"\nversion = "1.2.3"\nlicense-file = "legal/LICENSE"\n',
            "legal/LICENSE": b"upstream crate MIT license\r\n",
            "sqlite3/sqlite3.h": disclaimer + b"\r\nint sqlite_fixture;",
        }
        sqlite = self.registry_package("libsqlite3-sys", files)
        self.select(sqlite)
        output = registry_notice_files(self.dependencies().registry_notices())
        self.assertEqual(output["libsqlite3-sys-1.2.3/legal/LICENSE"], files["legal/LICENSE"])
        self.assertEqual(output["libsqlite3-sys-1.2.3/sqlite3/NOTICE.txt"], disclaimer + b"\n")
        self.assertEqual(
            [record["directory"] for record in json.loads(output[REGISTRY_NOTICE_INDEX])],
            ["libsqlite3-sys-1.2.3", "public-dep-1.2.3"],
        )
        self.assertFalse((self.root / "ThirdParty").exists())

    def test_notice_reread_rejects_bytes_changed_after_registry_verification(self):
        crate = Path(self.registry["manifest_path"]).parent
        tree_hashes = registry_sources._tree_hashes

        def replace_notice(root):
            digests = tree_hashes(root)
            if root == crate:
                (crate / "LICENSE-MIT").write_bytes(b"Unverified notice")
            return digests

        dependencies = self.dependencies(archive_index=registry_sources.RegistryArchiveIndex())
        dependencies.provenance()
        with (
            patch.object(registry_sources, "_tree_hashes", side_effect=replace_notice),
            self.assertRaisesRegex(RuntimeError, "verified locked archive"),
        ):
            dependencies.registry_notices()
        self.assertFalse((self.root / "ThirdParty").exists())

    def test_runtime_notice_requires_retained_upstream_provenance(self):
        with self.assertRaisesRegex(RuntimeError, "Missing retained Rust provenance"):
            runtime_notice_files(self.root, self.env)
        self.assertEqual(self.calls, [])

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
                CargoDependencies(self.root, ["sample-ffi"], TARGETS, self.env)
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

    def test_git_status_timeout_identifies_the_worktree_check_and_stops_inspection(self):
        self.add_git()
        dependencies = self.dependencies()
        prefix = ["git", *registry_sources._GIT_INSPECTION_OPTIONS]

        def command(arguments, **options):
            if arguments[: len(prefix) + 1] == [*prefix, "status"]:
                raise subprocess.TimeoutExpired(arguments, 120, stderr=b"fixture-private-path")
            return self.command(arguments, **options)

        with (
            patch.object(subprocess, "check_output", side_effect=command) as run,
            self.assertRaises(RuntimeError) as error,
        ):
            dependencies.provenance()
        self.assertEqual(
            str(error.exception),
            "Offline Cargo dependency inspection failed (Git worktree status): timed out",
        )
        self.assertEqual(
            [call.args[0][len(prefix)] for call in run.call_args_list], ["rev-parse", "status"]
        )


class RuntimeRetentionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.root = self.base / "sdk"
        self.root.mkdir()
        (self.root / "rust-toolchain.toml").write_text('[toolchain]\nchannel="1.99.1"\n')
        self.destination = self.root / "ThirdParty/Rust"
        self.env = {"PATH": "/not-a-real-tool-path"}
        self.revision = "a" * 40
        self.files = {
            name: ("Public Rust 1.99.1 notice: " + name).encode()
            for name in ("LICENSE-APACHE", "LICENSE-MIT", "COPYRIGHT", "COPYRIGHT-library.html")
        }
        self.source = self.base / "public-rust-source"
        self.source.mkdir()
        (self.source / "version").write_text("1.99.1\n")
        (self.source / "git-commit-hash").write_text(self.revision + "\n")
        for name, data in self.files.items():
            (self.source / name).write_bytes(data)
        self.sysroot = self.base / "compiler-sysroot"
        self.compiler_notice = self.sysroot / "share/doc/rust/COPYRIGHT-library.html"
        self.compiler_notice.parent.mkdir(parents=True)
        self.compiler_notice.write_bytes(self.files["COPYRIGHT-library.html"])
        self.commands = patch.object(
            subprocess,
            "check_output",
            side_effect=AssertionError("Unexpected native command"),
        )
        self.command = self.commands.start()
        self.addCleanup(self.commands.stop)

    def retain(self, source=None):
        return retain_runtime_notices(
            self.root, self.env, self.source if source is None else source
        )

    def install_compiler_fixture(self, *, release="1.99.1", revision=None, sysroot=None):
        compiler = str(self.base / "selected-rustc")
        revision = revision if revision is not None else self.revision
        sysroot = sysroot if sysroot is not None else self.sysroot
        self.env["RUSTC"] = compiler

        def command(arguments, *, cwd, env, **options):
            self.assertEqual(cwd, self.root)
            self.assertEqual(arguments[0], compiler)
            self.assertEqual(env["RUSTUP_AUTO_INSTALL"], "0")
            self.assertEqual(env["CARGO_NET_OFFLINE"], "true")
            self.assertIn("timeout", options)
            if arguments[1:] == ["--version", "--verbose"]:
                return (
                    f"rustc {release} fixture\r\nrelease: {release}\r\ncommit-hash: {revision}\r\n"
                ).encode()
            self.assertEqual(arguments[1:], ["--print", "sysroot"])
            return (str(sysroot) + "\r\n").encode()

        self.command.side_effect = command

    def test_scoped_runtime_retention_and_verification_preserve_other_owners(self):
        self.retain()
        original = self.tree()
        relative = "ThirdParty/HostCore"
        retain_runtime_notices(self.root, self.env, self.source, notice_directory=relative)
        self.install_compiler_fixture()
        manifest = self.root / relative / "Rust/provenance.json"
        self.assertEqual(
            runtime_notice_files(self.root, self.env, notice_directory=relative),
            self.files | {"provenance.json": manifest.read_bytes()},
        )
        self.assertEqual(self.tree(), original)
        (self.root / relative / "Rust/LICENSE-MIT").write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "differs"):
            runtime_notice_files(self.root, self.env, notice_directory=relative)

    def test_cli_retains_rust_notices_for_the_selected_product(self):
        (self.root / "sdk-tooling.toml").write_text(
            '[[native.artifacts]]\nid = "external"\nsymbol_prefix = "external_"\n'
            'notice_directory = "legal/External"\n'
            '[[native.artifacts]]\nid = "other"\nsymbol_prefix = "other_"\n'
        )
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).resolve().parents[1] / "ci/run_sdk_tooling.py"),
                "retain-rust-notices",
                "--source",
                str(self.source),
                "--product",
                "external",
            ],
            cwd=self.root,
            check=True,
        )
        retained = self.root / "legal/External/Rust"
        result = json.loads((retained / "provenance.json").read_bytes())
        self.assertEqual(result["version"], "1.99.1")
        self.assertEqual(
            sorted(path.name for path in retained.iterdir()),
            ["COPYRIGHT", "LICENSE-APACHE", "LICENSE-MIT", "provenance.json"],
        )
        self.assertFalse(self.destination.exists())

    def tree(self):
        return {
            p.relative_to(self.destination).as_posix(): p.read_bytes()
            for p in self.destination.rglob("*")
            if p.is_file()
        }

    def source_manifest(self):
        manifest = {
            "version": "1.99.1",
            "provenance": {
                "repository": "https://github.com/rust-lang/rust",
                "revision": self.revision,
                "sourceArchiveURL": "https://static.rust-lang.org/dist/rustc-1.99.1-fixture.tar.xz",
                "sourceArchiveSHA256": "b" * 64,
            },
            "files": {
                name: {"bytes": len(data), "sha256": sha(data)} for name, data in self.files.items()
            },
        }
        (self.source / "provenance.json").write_text(json.dumps(manifest))
        return manifest

    def test_explicit_public_tree_retains_three_originals_and_pins_four_exact_files(self):
        result = self.retain()
        self.assertEqual(result["version"], "1.99.1")
        self.assertEqual(result["provenance"]["kind"], "public-release-tree")
        self.assertEqual(result["provenance"]["revision"], self.revision)
        self.assertEqual(result["provenance"]["sourceFiles"], {name: name for name in self.files})
        self.assertEqual(json.loads((self.destination / "provenance.json").read_text()), result)
        for name in ("COPYRIGHT", "LICENSE-APACHE", "LICENSE-MIT"):
            self.assertEqual((self.destination / name).read_bytes(), self.files[name])
        html = "COPYRIGHT-library.html"
        self.assertFalse((self.destination / html).exists())
        self.assertEqual(result["files"][html]["sha256"], sha(self.files[html]))
        self.assertNotIn(str(self.base), json.dumps(result))
        self.command.assert_not_called()

    def test_environment_source_and_explicit_argument_precedence(self):
        self.env["SDK_TOOLING_RUST_NOTICE_SOURCE"] = str(self.source)
        result = retain_runtime_notices(self.root, self.env)
        self.assertEqual(result["files"]["COPYRIGHT"]["sha256"], sha(self.files["COPYRIGHT"]))
        self.env["SDK_TOOLING_RUST_NOTICE_SOURCE"] = str(self.base / "missing-source")
        self.assertEqual(self.retain()["provenance"]["kind"], "retained-manifest")
        self.command.assert_not_called()

    def test_public_source_manifest_validates_version_hashes_revision_and_archive_identity(self):
        manifest = self.source_manifest()
        expected = manifest["files"].copy()
        relative = "notices/LICENSE-MIT"
        (self.source / "notices").mkdir()
        (self.source / "LICENSE-MIT").rename(self.source / relative)
        manifest["files"]["LICENSE-MIT"] = expected["LICENSE-MIT"] | {"path": relative}
        manifest["provenance"]["repository"] = "rust-lang/rust"
        (self.source / "provenance.json").write_text(json.dumps(manifest))

        result = self.retain()
        self.assertEqual(result["provenance"]["kind"], "public-source-manifest")
        self.assertEqual(result["provenance"]["repository"], runtime_notices.RUST_REPOSITORY)
        self.assertEqual(result["provenance"]["sourceArchiveSHA256"], "b" * 64)
        self.assertEqual(
            result["provenance"]["sourceManifestSHA256"],
            sha((self.source / "provenance.json").read_bytes()),
        )
        self.assertEqual(result["files"], expected)

    def test_source_manifest_corrupt_file_fails_without_sdk_writes(self):
        self.source_manifest()
        (self.source / "LICENSE-MIT").write_text("changed")
        with self.assertRaisesRegex(RuntimeError, "differs from its explicit provenance"):
            self.retain()
        self.assertFalse((self.root / "ThirdParty").exists())

    def test_source_manifest_cannot_claim_another_sdk_as_its_public_origin(self):
        manifest = self.source_manifest()
        manifest["provenance"]["repository"] = "naviapps/configuration-storage"
        (self.source / "provenance.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(RuntimeError, "lacks public Rust"):
            self.retain()
        self.assertFalse(self.destination.exists())

    def test_version_mismatch_has_no_source_or_compiler_fallback(self):
        (self.source / "version").write_text("1.99.0\n")
        with self.assertRaisesRegex(RuntimeError, "version differs from the SDK pin"):
            self.retain()
        self.assertFalse(self.destination.exists())
        self.command.assert_not_called()

    def test_incomplete_static_source_does_not_generate_or_substitute_missing_notice(self):
        (self.source / "COPYRIGHT-library.html").unlink()
        with self.assertRaisesRegex(RuntimeError, "source is incomplete"):
            self.retain()
        self.assertFalse(self.destination.exists())
        self.command.assert_not_called()

    def test_valid_retained_notices_need_no_rust_source_docs_or_working_compiler(self):
        manifest = self.retain()
        before = self.tree()
        result = retain_runtime_notices(self.root, {"RUSTC": "/missing/rustc"})
        self.assertEqual(result["provenance"]["kind"], "retained-manifest")
        self.assertEqual(result["version"], manifest["version"])
        self.assertEqual(result["files"], manifest["files"])
        self.assertEqual(before, self.tree())
        self.command.assert_not_called()

    def test_runtime_notice_files_read_the_exact_compiler_original_without_source_writes(self):
        self.retain()
        before = self.tree()
        self.install_compiler_fixture()
        original_env = self.env.copy()
        self.assertEqual(
            runtime_notice_files(self.root, self.env),
            self.files | {"provenance.json": before["provenance.json"]},
        )
        self.assertNotIn("COPYRIGHT-library.html", before)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.env, original_env)
        self.assertEqual(self.command.call_count, 2)

    def test_runtime_notice_capture_reuses_the_verified_compiler_and_reported_sysroot(self):
        self.retain()
        alias = self.base / "compiler alias"
        symlink_or_skip(self, alias, self.sysroot, target_is_directory=True)
        self.install_compiler_fixture(sysroot=alias)

        files, compiler = runtime_notice_files_with_compiler(self.root, self.env)

        self.assertEqual(
            files[runtime_notices.LIBRARY_NOTICE], self.files["COPYRIGHT-library.html"]
        )
        self.assertEqual(compiler.banner, "rustc 1.99.1 fixture")
        self.assertEqual(compiler.version, "1.99.1")
        self.assertEqual(compiler.revision, self.revision)
        self.assertEqual(compiler.sysroot, alias)
        self.assertEqual(
            compiler.report,
            f"rustc 1.99.1 fixture\nrelease: 1.99.1\ncommit-hash: {self.revision}\n",
        )
        self.assertEqual(self.command.call_count, 2)

    def test_bundled_notices_preserve_bytes_and_do_not_mask_a_partial_local_snapshot(self):
        self.retain()
        retained = runtime_notice_inputs(self.root)
        catalog = self.base / "catalog"
        bundled = catalog / "1.99.1"
        catalog.mkdir()
        self.destination.rename(bundled)
        with patch.object(cargo_module, "BUNDLED_RUST_NOTICES", catalog):
            self.assertEqual(runtime_notice_inputs(self.root), retained)
            self.command.assert_not_called()
            self.install_compiler_fixture()
            self.assertEqual(
                runtime_notice_files(self.root, self.env),
                retained | {"COPYRIGHT-library.html": self.files["COPYRIGHT-library.html"]},
            )
            self.assertFalse(self.destination.exists())
            self.destination.mkdir()
            with self.assertRaisesRegex(RuntimeError, "Missing retained Rust provenance"):
                runtime_notice_inputs(self.root)

    def test_retained_runtime_provenance_preserves_original_bytes_and_requires_public_origin(self):
        manifest = self.retain()
        path = self.destination / "provenance.json"
        raw = json.dumps(manifest, indent=4).encode() + b"\r\n"
        path.write_bytes(raw)

        retained, originals = runtime_notices.read_retained(self.destination, "1.99.1", exact=True)
        self.assertEqual(retained, manifest)
        self.assertEqual(originals["provenance.json"], raw)
        self.command.assert_not_called()

        self.install_compiler_fixture()
        self.assertEqual(
            runtime_notices.notice_files(self.root, self.destination, env=self.env, exact=True),
            self.files | {"provenance.json": raw},
        )

        self.command.reset_mock()
        unowned = self.destination / "unowned"
        unowned.write_text("outside the retained Rust files")
        with self.assertRaisesRegex(ValueError, "unowned path"):
            runtime_notices.notice_files(self.root, self.destination, env=self.env, exact=True)
        self.command.assert_not_called()
        unowned.unlink()

        manifest.pop("provenance")
        manifest["compiler"] = f"release: 1.99.1\ncommit-hash: {self.revision}\n"
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "requires the full Rust release commit"):
            runtime_notices.notice_files(self.root, self.destination, env=self.env, exact=True)
        self.command.assert_not_called()

    def test_retained_runtime_rejects_repeated_fields_before_compiler_resolution(self):
        self.retain()
        path = self.destination / "provenance.json"
        raw = path.read_bytes()
        path.write_bytes(raw.replace(b'"version": ', b'"version": "1.99.2", "version": ', 1))
        with self.assertRaisesRegex(RuntimeError, "Duplicate Rust notice manifest field"):
            runtime_notice_files(self.root, self.env)
        self.command.assert_not_called()

    def test_runtime_notice_files_require_exact_release_commit_and_installed_sysroot(self):
        self.retain()
        for options, message in (
            ({"release": "1.99.0"}, "release and commit"),
            ({"revision": "b" * 40}, "release and commit"),
            ({"sysroot": Path("relative")}, "installed absolute sysroot"),
        ):
            with self.subTest(options=options):
                self.install_compiler_fixture(**options)
                with self.assertRaisesRegex(RuntimeError, message):
                    runtime_notice_files(self.root, self.env)

    def test_runtime_notice_files_never_use_a_checkout_html_fallback(self):
        self.retain()
        html = "COPYRIGHT-library.html"
        (self.destination / html).write_bytes(self.files[html])
        self.install_compiler_fixture()
        for data in (b"corrupt compiler HTML", None):
            with self.subTest(data=data):
                if data is None:
                    self.compiler_notice.unlink()
                    message = "regular file"
                else:
                    self.compiler_notice.write_bytes(data)
                    message = "differs from retained provenance"
                with self.assertRaisesRegex(RuntimeError, message):
                    runtime_notice_files(self.root, self.env)

    def test_runtime_notice_files_reject_sysroot_links_with_matching_bytes(self):
        self.retain()
        self.install_compiler_fixture()
        self.compiler_notice.unlink()
        symlink_or_skip(self, self.compiler_notice, self.source / "COPYRIGHT-library.html")
        with self.assertRaisesRegex(RuntimeError, "escapes its installed sysroot"):
            runtime_notice_files(self.root, self.env)

    def test_explicit_mismatching_source_cannot_silently_upgrade_existing_copy(self):
        self.retain()
        before = self.tree()
        (self.source / "version").write_text("1.99.0\n")
        with self.assertRaisesRegex(RuntimeError, "version differs"):
            self.retain()
        self.assertEqual(before, self.tree())

    def test_same_version_different_source_notice_hashes_preserve_existing_copy(self):
        self.retain()
        before = self.tree()
        (self.source / "COPYRIGHT-library.html").write_text(
            "different source bytes, same release stamp"
        )
        with self.assertRaisesRegex(RuntimeError, "no upgrade performed"):
            self.retain()
        self.assertEqual(before, self.tree())

    def test_retained_corruption_is_not_silently_repaired_from_available_source(self):
        self.retain()
        (self.destination / "LICENSE-MIT").write_text("changed retained original")
        with self.assertRaisesRegex(RuntimeError, "differs from retained provenance"):
            self.retain()
        self.assertEqual(
            (self.destination / "LICENSE-MIT").read_text(), "changed retained original"
        )

    def test_sibling_sdk_copy_is_rejected_even_with_valid_retention_provenance(self):
        self.retain()
        other = self.base / "another-sdk"
        other.mkdir()
        (other / "rust-toolchain.toml").write_text('[toolchain]\nchannel="1.99.1"\n')
        with self.assertRaisesRegex(RuntimeError, "not an upstream source"):
            retain_runtime_notices(other, self.env, source=self.destination)
        self.assertFalse((other / "ThirdParty").exists())

    def test_existing_unmanifested_equal_files_are_adopted_without_replacing_manual_material(self):
        self.destination.mkdir(parents=True)
        (self.destination / "LICENSE-MIT").write_bytes(self.files["LICENSE-MIT"])
        (self.destination / "README-original.txt").write_text("manual explanation")
        self.retain()
        self.assertEqual(
            (self.destination / "README-original.txt").read_text(), "manual explanation"
        )
        self.assertEqual((self.destination / "LICENSE-MIT").read_bytes(), self.files["LICENSE-MIT"])

    def test_existing_unmanifested_different_file_is_preserved(self):
        self.destination.mkdir(parents=True)
        (self.destination / "COPYRIGHT").write_text("manual original")
        with self.assertRaisesRegex(RuntimeError, "preserving originals"):
            self.retain()
        self.assertEqual((self.destination / "COPYRIGHT").read_text(), "manual original")
        self.assertFalse((self.destination / "provenance.json").exists())

    def test_initial_retention_requires_a_verified_public_source(self):
        with self.assertRaisesRegex(RuntimeError, "Supply a verified public Rust notice source"):
            retain_runtime_notices(self.root, self.env)
        self.assertFalse((self.root / "ThirdParty").exists())
        self.command.assert_not_called()

    def test_manifest_relative_source_file_cannot_escape_its_public_tree(self):
        manifest = self.source_manifest()
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "LICENSE-MIT").write_bytes(self.files["LICENSE-MIT"])
        symlink_or_skip(self, self.source / "redirect", outside, target_is_directory=True)
        manifest["files"]["LICENSE-MIT"]["path"] = "redirect/LICENSE-MIT"
        (self.source / "provenance.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(RuntimeError, "escapes its selected tree"):
            self.retain()
        self.assertFalse(self.destination.exists())

    def test_interrupt_after_runtime_notice_link_rolls_back_its_file(self):
        self.destination.mkdir(parents=True)
        (self.destination / "README-original.txt").write_text("manual original")
        before = self.tree()
        link = os.link

        def interrupt(source, target):
            link(source, target)
            raise KeyboardInterrupt()

        with patch("sdk_tooling.cargo.os.link", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.retain()
        self.assertEqual(before, self.tree())
        self.retain()
        self.assertTrue((self.destination / "provenance.json").is_file())

    def test_interrupt_after_runtime_provenance_link_keeps_complete_tree(self):
        link = os.link

        def interrupt(source, target):
            link(source, target)
            if Path(target).name == "provenance.json":
                raise KeyboardInterrupt()

        with patch("sdk_tooling.cargo.os.link", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.retain()
        committed = self.tree()
        self.assertIn("provenance.json", committed)
        self.retain()
        self.assertEqual(committed, self.tree())

    def test_failed_manifest_publication_rolls_back_only_new_files(self):
        self.destination.mkdir(parents=True)
        (self.destination / "LICENSE-MIT").write_bytes(self.files["LICENSE-MIT"])
        (self.destination / "README-original.txt").write_text("manual original")
        before = self.tree()
        link = os.link

        def fail_manifest(source, target):
            if Path(target).name == "provenance.json":
                raise OSError("injected publish failure")
            return link(source, target)

        with patch("sdk_tooling.cargo.os.link", side_effect=fail_manifest):
            with self.assertRaises(OSError):
                self.retain()
        self.assertEqual(before, self.tree())


if __name__ == "__main__":
    unittest.main()
