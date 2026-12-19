"""Exercise actual delivery, identity verification and isolation with a fake SDK builder."""

import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sdk_tooling import windows
from sdk_tooling.cargo import git_package_identity
from sdk_tooling.consumers import rust_c, rust_git, workspace

GIT_URL = "https://producer.example.org:8443/team/sdk/fixture.git"
DEPENDENCY_URL = "https://git.example.net/team/libs/dependency"
FIXTURE_RUSTC_REPORT = "release: 1.99.1\nhost: aarch64-apple-darwin\n"

CLIENT_CARGO = """\
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

settings = json.loads(Path(sys.argv[1]).read_bytes())
action, *flags = sys.argv[2:]
cwd = Path.cwd().resolve()
producer = settings.get("producer")
if producer and cwd == Path(producer["root"]):
    variables = (
        "CARGO_HOME", "CARGO_NET_OFFLINE", "RUSTUP_AUTO_INSTALL",
        "XDG_CONFIG_HOME", "GH_TOKEN", "VM_RUNNER_SOURCE_MANIFEST",
    )
    invocation = {
        "cwd": str(cwd), "args": [action, *flags],
        "env": {key: os.environ[key] for key in variables if key in os.environ},
    }
    Path(producer["invocation"]).write_text(json.dumps(invocation), encoding="utf-8")
    sys.stdout.buffer.write(Path(producer["metadata"]).read_bytes())
    sys.exit(0)

cache = Path(os.environ["CARGO_HOME"])
assert cache == cwd.parent / "cargo-home"
assert Path(os.environ["CARGO_TARGET_DIR"]) == cwd.parent / "target"
assert os.environ["GIT_ALLOW_PROTOCOL"] == "file"
assert os.environ["RUSTUP_TOOLCHAIN"] == "1.99.1"
assert os.environ["RUSTUP_AUTO_INSTALL"] == "0"
for key in ("GH_TOKEN", "GIT_CONFIG_COUNT", "GITHUB_TOKEN", "RUSTFLAGS",
            "VM_RUNNER_SOURCE_MANIFEST"):
    assert key not in os.environ
for key, value in settings.get("excluded_environment", {}).items():
    assert os.environ[key] != value
with Path(settings["log"]).open("a", encoding="utf-8") as log:
    print(json.dumps({"action": action, "cache": str(cache), "cwd": str(cwd)}), file=log)

lock = cwd / "Cargo.lock"
modes = settings.get("modes")
if action == ("fetch" if modes else "metadata"):
    assert not lock.exists()
    assert not list(cache.iterdir())
    assert "--locked" not in flags and "--offline" not in flags
    manifest = tomllib.loads((cwd / "Cargo.toml").read_text(encoding="utf-8"))
    for name, expected in settings.get("manifest", {}).items():
        assert manifest[name] == expected
    if mirrors := settings.get("mirrors"):
        config = Path(os.environ["GIT_CONFIG_GLOBAL"]).read_text(encoding="utf-8")
        assert config.count("insteadOf = ") == len(mirrors)
        for url, revision in mirrors:
            checkout = cache / revision
            subprocess.run(["git", "clone", "--quiet", url, checkout], check=True)
            head = subprocess.check_output(["git", "-C", checkout, "rev-parse", "HEAD"])
            assert head.decode().strip() == revision
    lock.write_bytes(settings["lock"].encode())

if action == "fetch":
    sys.exit(0)

mode = None
if modes:
    assert "--locked" in flags and "--offline" in flags
    assert "--no-default-features" in flags
    mode = flags[flags.index("--features") + 1] if "--features" in flags else "recognition"

if action == "run":
    assert flags[:2] == ["--locked", "--offline"]
    runtime = Path(flags[-1])
    assert not list(runtime.iterdir())
    assert runtime.name == (mode or "files")
    if report := settings.get("report"):
        report = Path(report)
        suffix = f".{mode}.cargo-metadata.json" if mode else ".cargo-metadata.json"
        assert report.with_suffix(suffix).is_file()
        assert report.with_suffix(".Cargo.lock").read_bytes() == settings["lock"].encode()
    if settings.get("fail_run"):
        sys.exit(1)
    if mode:
        print(mode + " passed")
    sys.exit(0)

assert action == "metadata"
assert flags[:2] == ["--format-version", "1"]
sources = settings["sources"]
if not modes:
    assert len(flags) == 2
    if sentinel := settings.get("occupy_metadata"):
        report = Path(settings["report"])
        report.with_suffix(".cargo-metadata.json").symlink_to(sentinel)
    marker = cache / "Cargo.toml"
    marker.touch()
    print(json.dumps({"packages": [
        {"name": name, "source": source, "version": settings["versions"].get(name, "1.0.0"),
         "manifest_path": str(marker)}
        for name, source in sources.items()
    ]}))
    sys.exit(0)

def edge(name, kind=None):
    return {"pkg": name, "dep_kinds": [{"kind": kind}]}

assert flags[2:4] == ["--filter-platform", "aarch64-apple-darwin"]
issue = settings.get("geometry_issue") if mode == "geometry" else None
active = modes[mode]
entries = [{"id": "client", "name": "client", "manifest_path": str(cwd / "Cargo.toml")}]
nodes = [{"id": "client", "features": [], "deps": [edge(name) for name in active]}]
for name in (*active, "paint"):
    manifest = cache / name / "Cargo.toml"
    manifest.parent.mkdir(exist_ok=True)
    manifest.touch()
    source = "wrong-source" if issue == "identity" and name == "rendering" else sources[name]
    entries.append({"id": name, "name": name, "source": source, "manifest_path": str(manifest)})
    draws = name == "rendering" and (mode == "raster" or issue is not None)
    nodes.append({
        "id": name,
        "features": ["raster"] if draws else [],
        "deps": [edge("paint", None if draws else "dev")] if name == "rendering" else [],
    })
if issue == "malformed-graph":
    del nodes[0]["features"]
print(json.dumps({"packages": entries, "resolve": {"root": "client", "nodes": nodes}}))
"""


class InstalledConsumersTests(unittest.TestCase):
    prepare_consumer_verifier = staticmethod(rust_git._prepare_consumer_verifier)

    @classmethod
    def setUpClass(cls):
        work = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        architecture = "x64" if os.name == "nt" else None
        env = workspace._environment(work, windows_architecture=architecture)
        if architecture:
            env, _ = windows.native_msvc_environment(
                windows.host_architecture(), env, target_architecture=architecture
            )
        root = Path(__file__).resolve().parents[1]
        env["RUSTUP_TOOLCHAIN"] = tomllib.loads((root / "rust-toolchain.toml").read_text())[
            "toolchain"
        ]["channel"]
        env["RUSTUP_AUTO_INSTALL"] = "0"
        cls.verifier = rust_git._prepare_consumer_verifier(
            work, env, windows.MSVC_TARGETS.get(architecture)
        )

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.prepare_verifier = self.enterContext(
            patch.object(rust_git, "_prepare_consumer_verifier", side_effect=self.prebuilt_verifier)
        )

    def prebuilt_verifier(self, work, env, target=None, *, executable=None, target_dir=None):
        return self.prepare_consumer_verifier(
            work, env, target, executable=executable or type(self).verifier.executable
        )

    def prepare_delivery(
        self, root, work, env, *, packages=("configuration-storage",), fixture=None, **options
    ):
        revision, tree = workspace._source_revision(root, None)
        request = {
            "producer_root": root,
            "source": root,
            "url": GIT_URL,
            "revision": revision,
            "tree": tree,
            "dependencies": {},
            "dependency_sources": None,
            "require_dependency_head": True,
            "locked": None,
            "inherited_notice": None,
            "work_uri": work.as_uri(),
            "optional": [],
        }
        request.update(options)
        git = dict.fromkeys(packages, git_package_identity(request["url"], revision))
        git.update(
            (name, git_package_identity(pin["git"], pin["rev"]))
            for name, pin in request["dependencies"].items()
        )
        request.setdefault("pins", {"git": git, "registry": {}})
        registry = request["pins"]["registry"]
        cargo, _, _ = self.fake_client_cargo(
            sources=git | dict.fromkeys(registry, rust_git.PUBLIC_REGISTRY),
            versions={name: pin["version"][1:] for name, pin in registry.items()},
        )
        client = work / "client"
        client.mkdir()
        manifest = client / "Cargo.toml"
        fixture = fixture if fixture is not None else root / "fixtures/consumers/rust"
        manifest.write_text(rust_git._rust_manifest_header(fixture), encoding="utf-8")
        self.prebuilt_verifier(work, env).run(
            dict(
                delivery=request,
                cargo=cargo,
                environment=dict(env, RUSTUP_TOOLCHAIN="1.99.1", RUSTUP_AUTO_INSTALL="0"),
                target=None,
                platform=None,
                modes=[],
            ),
            resolved=lambda *_: None,
            mode_completed=lambda *_: None,
        )
        return tomllib.loads(manifest.read_text(encoding="utf-8"))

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
            argv=argv,
            **options,
        )

    def test_complete_bundle_delivers_exact_source_through_canonical_url(self):
        root = self.repository()
        rev, tree = workspace._source_revision(root, None)
        bundle = self.work / "sdk.bundle"
        workspace._git(root, "bundle", "create", str(bundle), "HEAD")
        task = self.directory("task")
        env = workspace._environment(task)
        self.prepare_delivery(root, task, env, source=bundle)
        mirror = task / "sdk.git"
        self.assertEqual(
            workspace._git(mirror, "rev-parse", "--is-shallow-repository", env=env), "false"
        )
        remote = self.work / "consumer-checkout"
        workspace._git(task, "clone", GIT_URL, str(remote), env=env)
        self.assertEqual(workspace._source_revision(remote, rev), (rev, tree))
        self.assertEqual(workspace._source_revision(root, rev), (rev, tree))

    def test_host_mirror_head_must_match_its_pin(self):
        root = self.repository()
        dependency, row = self.dependency_repository()
        revision, tree = workspace._source_revision(dependency, None)
        (dependency / "producer").write_text("another revision", encoding="utf-8")
        self.commit(dependency)
        bundle = self.work / "dependency.bundle"
        workspace._git(dependency, "bundle", "create", str(bundle), "HEAD")
        request = {
            "dependencies": {"dependency": {"git": row["url"], "rev": revision}},
            "dependency_sources": {row["url"]: bundle},
        }

        task = self.directory("ci")
        env = workspace._environment(task)
        with self.assertRaisesRegex(ValueError, "HEAD differs from the SDK Git pin"):
            self.prepare_delivery(root, task, env, **request)
        self.assertFalse(Path(env["GIT_CONFIG_GLOBAL"]).exists())

        task = self.directory("local")
        env = workspace._environment(task)
        self.prepare_delivery(root, task, env, require_dependency_head=False, **request)
        mirror = task / "dependency-0.git"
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

    def fake_producer_cargo(self):
        metadata = self.work / "producer-metadata.json"
        capture = self.work / "producer-cargo-invocation.json"
        script = self.work / "producer_cargo.py"
        script.write_text(
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "keys = ('CARGO_HOME', 'CARGO_NET_OFFLINE', 'RUSTUP_AUTO_INSTALL', "
            "'XDG_CONFIG_HOME', 'GH_TOKEN', 'VM_RUNNER_SOURCE_MANIFEST')\n"
            f"Path({str(capture)!r}).write_text(json.dumps(dict("
            "cwd=os.getcwd(), args=sys.argv[1:], env={k: os.environ[k] "
            "for k in keys if k in os.environ})), encoding='utf-8')\n"
            f"sys.stdout.buffer.write(Path({str(metadata)!r}).read_bytes())\n",
            encoding="utf-8",
        )
        return self.python_launcher(script), metadata, capture

    def python_launcher(self, script, *arguments):
        args = [str(script), *map(str, arguments)]
        if os.name == "nt":
            launcher = script.with_suffix(".cmd")
            command = " ".join([f'"{sys.executable}"', "-I", *(f'"{arg}"' for arg in args)])
            launcher.write_text(f"@{command} %*\n", encoding="utf-8")
        else:
            launcher = script.with_suffix("")
            command = shlex.join([sys.executable, "-I", *args])
            launcher.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
            launcher.chmod(0o755)
        return launcher

    def fake_client_cargo(self, *, sources, versions=None, **defaults):
        script = self.work / "fixture_cargo.py"
        script.write_text(CLIENT_CARGO, encoding="utf-8")
        settings = self.work / "fixture-cargo.json"
        log = self.work / "cargo-invocations.jsonl"
        versions = versions or {}
        lock = "".join(
            f'[[package]]\nname = "{name}"\nversion = "{versions.get(name, "1.0.0")}"\n'
            f'source = "{source}"\n'
            for name, source in sources.items()
        )

        def configure(**changes):
            settings.write_text(
                json.dumps(
                    dict(defaults, sources=sources, lock=lock, log=str(log), versions=versions)
                    | changes
                ),
                encoding="utf-8",
            )
            log.write_text("", encoding="utf-8")

        configure()
        return self.python_launcher(script, settings), configure, log

    @staticmethod
    def cargo_commands(log):
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def cargo_actions(self, log):
        return [command["action"] for command in self.cargo_commands(log)]

    def rustc_preflight(self, command, *, cwd, env):
        self.assertEqual(command[1:], ["-vV"])
        self.assertNotIn("CARGO_HOME", env)
        self.assertEqual(env["RUSTUP_AUTO_INSTALL"], "0")
        return SimpleNamespace(stdout=FIXTURE_RUSTC_REPORT)

    def use_fake_cargo(self, executable, *, runner=None):
        original = rust_git._run_rust
        which = shutil.which

        def run(*args, **options):
            return original(*args, runner=runner or self.rustc_preflight, **options)

        def select(name, **options):
            return str(executable) if name == "cargo" else which(name, **options)

        self.enterContext(patch.object(rust_git, "_run_rust", side_effect=run))
        self.enterContext(patch.object(shutil, "which", side_effect=select))

    def test_additional_sdk_uses_exact_file_only_delivery(self):
        root = self.repository()
        source, row = self.dependency_repository()
        producer_cache = self.directory("producer-cache")
        source = source.rename(producer_cache / source.name)
        manifest = source / "crates/dependency/Cargo.toml"
        manifest.parent.mkdir(parents=True)
        manifest.touch()
        notice = source / "ThirdParty/LICENSE"
        notice.parent.mkdir()
        notice.write_text("Example license\n", encoding="utf-8")
        self.commit(source)
        shutil.copytree(notice.parent, root / notice.parent.name)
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
        host_config = self.directory("host-config")
        (host_config / "git").mkdir()
        (host_config / "git" / "ignore").write_text("/local-editor/\n", encoding="utf-8")
        (root / "local-editor").mkdir()
        (root / "local-editor" / "session").touch()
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
        producer_metadata = self.work / "producer-metadata.json"
        producer_invocation = self.work / "producer-cargo-invocation.json"
        producer_metadata.write_text(
            json.dumps(
                {
                    "workspace_root": str(root),
                    "packages": [
                        {
                            "name": "dependency",
                            "version": "0.1.0",
                            "source": extra,
                            "manifest_path": str(manifest),
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        (manifest.parent / "untracked").touch()
        pin = {"git": DEPENDENCY_URL, "rev": revision}
        cargo, configure, log = self.fake_client_cargo(
            sources=sources,
            producer={
                "root": str(root),
                "metadata": str(producer_metadata),
                "invocation": str(producer_invocation),
            },
            excluded_environment={
                "CARGO_HOME": str(producer_cache),
                "XDG_CONFIG_HOME": str(host_config),
            },
            manifest={
                "dependencies": {
                    "configuration-storage": {"git": GIT_URL, "rev": producer},
                    "dependency": pin,
                }
            },
            mirrors=[(GIT_URL, producer), (DEPENDENCY_URL, revision)],
        )
        self.use_fake_cargo(cargo)
        for delivery in ("controller", "explicit", "lock"):
            report = self.work / f"evidence-{delivery}.json"
            configure(report=str(report))
            selected = dict(
                os.environ,
                CARGO_HOME=str(producer_cache),
                XDG_CONFIG_HOME=str(host_config),
                GH_TOKEN="fixture",
            )
            selected["GIT_CONFIG_GLOBAL"] = str(config) if delivery == "controller" else os.devnull
            # A missing controller rewrite must not affect an explicit caller-provided source.
            if delivery == "lock":
                selected.pop("VM_RUNNER_SOURCE_MANIFEST", None)
            else:
                selected["VM_RUNNER_SOURCE_MANIFEST"] = str(self.work / "manifest.json")
            with (
                self.subTest(delivery=delivery),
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
                self.cli(
                    root,
                    argv,
                    rust_git_dependencies={"dependency": pin},
                    rust_inherited_notice=("dependency", "ThirdParty"),
                )
                self.assertEqual(producer_invocation.exists(), delivery == "lock")
                if delivery == "lock":
                    invocation = json.loads(producer_invocation.read_bytes())
                    self.assertEqual(Path(invocation["cwd"]), root)
                    self.assertEqual(
                        invocation["args"],
                        [
                            "metadata",
                            "--locked",
                            "--offline",
                            "--format-version",
                            "1",
                            "--filter-platform",
                            "host-tuple",
                        ],
                    )
                    self.assertEqual(
                        invocation["env"],
                        {
                            "CARGO_HOME": str(producer_cache),
                            "CARGO_NET_OFFLINE": "true",
                            "RUSTUP_AUTO_INSTALL": "0",
                            "XDG_CONFIG_HOME": str(host_config),
                        },
                    )
                evidence = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(evidence["state"], "passed")
                self.assertEqual(evidence["rust"]["mirrorTree"], tree)
                self.assertEqual(evidence["rust"]["gitIdentity"], sources["configuration-storage"])
                self.assertEqual(evidence["rust"]["gitDependencies"], {"dependency": extra})
                self.assertTrue(
                    all(
                        not Path(json.loads(row)["cwd"]).is_relative_to(root)
                        for row in log.read_text(encoding="utf-8").splitlines()
                    )
                )

        producer_invocation.unlink()
        with (
            patch.dict(
                os.environ,
                GIT_CONFIG_GLOBAL=os.devnull,
                VM_RUNNER_SOURCE_MANIFEST=str(self.work / "manifest.json"),
                XDG_CONFIG_HOME=str(host_config),
            ),
        ):
            with self.assertRaisesRegex(
                ValueError, "^Supply a local Git mirror with --git-dependency-source$"
            ):
                self.cli(
                    root,
                    ["--language", "rust", "--git-dependencies-from-lock"],
                    rust_git_dependencies={"dependency": pin},
                )

            relative_notice = "ThirdParty/LICENSE"
            (root / relative_notice).write_text("Changed license\n", encoding="utf-8")
            workspace._git(root, "add", "--", relative_notice)
            workspace._git(root, "commit", "--quiet", "-m", "Changed notice")
            with self.assertRaisesRegex(ValueError, "inherited Git notice tree differs"):
                self.cli(
                    root,
                    ["--git-dependency-source", f"{DEPENDENCY_URL}={source}"],
                    rust_git_dependencies={"dependency": pin},
                    rust_inherited_notice=("dependency", "ThirdParty"),
                )
        self.assertFalse(producer_invocation.exists())

    def test_locked_dependency_delivery_requires_matching_workspace_source_lock_and_head(self):
        root = self.repository()
        dependency, row = self.dependency_repository()
        manifest = dependency / "Cargo.toml"
        manifest.touch()
        self.commit(dependency)
        revision = workspace._git(dependency, "rev-parse", "HEAD")
        identity = git_package_identity(row["url"], revision)
        (root / "Cargo.lock").write_text(
            'version = 4\n\n[[package]]\nname = "dependency"\nversion = "0.1.0"\n'
            f'source = "{identity}"\n',
            encoding="utf-8",
        )
        self.commit(root)
        executable, metadata, _ = self.fake_producer_cargo()
        package = {
            "name": "dependency",
            "version": "0.1.0",
            "source": identity,
            "manifest_path": str(manifest),
        }
        for scenario, reported_root, reported_package, diagnostic in (
            ("workspace", self.work, package, "different workspace root"),
            ("missing-source", root, package | {"source": None}, "select one immutable"),
            (
                "branch-source",
                root,
                package | {"source": identity.replace("?rev=", "?branch=")},
                "select one immutable",
            ),
            ("lock-version", root, package | {"version": "9.0.0"}, "no exact Cargo.lock identity"),
            ("checkout-head", root, package, "checkout for dependency differs"),
        ):
            with self.subTest(scenario=scenario):
                if scenario == "checkout-head":
                    workspace._git(dependency, "commit", "--quiet", "--allow-empty", "-m", "Moved")
                metadata.write_text(
                    json.dumps(
                        {"workspace_root": str(reported_root), "packages": [reported_package]}
                    ),
                    encoding="utf-8",
                )
                work = self.directory(scenario)
                env = workspace._environment(work)
                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.prepare_delivery(
                        root,
                        work,
                        env,
                        dependencies={"dependency": {"git": row["url"], "rev": revision}},
                        locked={
                            "target": "host-tuple",
                            "cargo_metadata": {
                                "cargo": executable,
                                "clear_env": True,
                                "set": dict(env, CARGO_NET_OFFLINE="true"),
                                "remove": [],
                            },
                        },
                    )
                self.assertFalse(Path(env["GIT_CONFIG_GLOBAL"]).exists())

    def test_only_imports_one_exact_file_rewrite_from_the_selected_git_config(self):
        env = workspace._environment(self.directory("client"))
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
        cargo, configure, log = self.fake_client_cargo(
            sources=identities,
            mirrors=[(GIT_URL, revision), *((row["url"], row["revision"]) for row in origins)],
        )
        self.use_fake_cargo(cargo)
        explicit = [
            "--git-dependency-source",
            f"{second_row['url']}={second}",
            "--git-dependency-source",
            f"{first_row['url']}={first}",
        ]
        for host_mirrors in (True, False):
            evidence = self.work / f"multiple-{host_mirrors}.json"
            configure(report=str(evidence))
            with (
                self.subTest(host_mirrors=host_mirrors),
                patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config) if host_mirrors else ""}),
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
                self.assertEqual(self.cargo_actions(log), ["metadata", "run"])
                summary = json.loads(evidence.read_text(encoding="utf-8"))
                self.assertEqual(summary["state"], "passed")
                self.assertEqual(
                    summary["rust"]["gitDependencies"],
                    {name: identities[name] for name in dependencies},
                )

        configure()
        (second / "producer").write_text("newer than the advertised pin", encoding="utf-8")
        self.commit(second)
        with (
            patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config)),
            self.assertRaisesRegex(ValueError, "mirror HEAD differs"),
        ):
            self.cli(root, ["--language", "rust"], rust_git_dependencies=dependencies)
        self.assertEqual(self.cargo_actions(log), [])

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
        self.assertEqual(self.cargo_actions(log), [])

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
        shallow = self.work / "shallow"
        workspace._git(self.work, "clone", "--depth=1", root.as_uri(), str(shallow))
        task = self.directory("task")
        with self.assertRaisesRegex(ValueError, "complete local mirror or bundle"):
            self.prepare_delivery(root, task, workspace._environment(task), source=shallow)
        self.assertFalse((task / "sdk.git").exists())

    def test_default_manifest_uses_only_the_verified_git_dependency_inputs(self):
        root = self.repository()
        fixture = self.directory("consumer")
        packages = ("preset-documents", "preset-documents-file-io")
        revision, _ = workspace._source_revision(root, None)
        task = self.directory("task")
        manifest = self.prepare_delivery(
            root, task, workspace._environment(task), packages=packages, fixture=fixture
        )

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
        root = self.repository()
        source, row = self.dependency_repository()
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
        revision, _ = workspace._source_revision(root, None)
        dependency = row["revision"]
        registry = {"tokio": {"version": "=1.54.1", "features": ["macros", "rt"]}}
        pins = {
            "git": dict.fromkeys(packages, git_package_identity(GIT_URL, revision))
            | {"dependency": git_package_identity(DEPENDENCY_URL, dependency)},
            "registry": registry,
        }
        task = self.directory("task")
        manifest = self.prepare_delivery(
            root,
            task,
            workspace._environment(task),
            packages=packages,
            fixture=fixture,
            dependencies={"dependency": {"git": DEPENDENCY_URL, "rev": dependency}},
            dependency_sources={DEPENDENCY_URL: source},
            pins=pins,
            optional=["rendering"],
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
                    rust_git._rust_manifest_header(fixture)

    def test_consumer_verifier_builds_offline_using_the_prepared_host_cache(self):
        work = self.directory("fresh")
        executable = work / "staged-registry"
        executable.touch()
        environment = workspace._environment(work)
        with (
            patch.dict(os.environ, CARGO_HOME=str(work / "prepared-cache")),
            patch.object(
                rust_git.cargo_tools,
                "build_executable",
                side_effect=subprocess.CalledProcessError(101, ["cargo", "build"]),
            ) as build,
        ):
            with self.assertRaisesRegex(ValueError, "cargo fetch --locked --manifest-path"):
                prepare = self.prepare_consumer_verifier
                prepare(work, environment)
            self.assertEqual(build.call_args.kwargs["env"]["CARGO_NET_OFFLINE"], "true")
            self.assertEqual(build.call_args.kwargs["env"]["RUSTUP_AUTO_INSTALL"], "0")
            self.assertEqual(
                build.call_args.kwargs["env"]["CARGO_HOME"], str(work / "prepared-cache")
            )
            build.reset_mock()
            self.assertEqual(
                prepare(work, environment, executable=executable).executable, executable
            )
            build.assert_not_called()

    def test_consumer_verifier_sanitizes_a_transport_startup_failure(self):
        def unexpected(*_):
            self.fail("A failed helper cannot send a checkpoint")

        with (
            patch.object(subprocess, "Popen", side_effect=OSError("private process error")),
            self.assertRaisesRegex(ValueError, "Cannot run") as failure,
        ):
            type(self).verifier.run({}, resolved=unexpected, mode_completed=unexpected)
        self.assertNotIn("private", str(failure.exception))

    def test_consumer_verifier_rejects_an_incomplete_or_invalid_session(self):
        for output, status, details in (
            (b"", 0, b""),
            (b"", 1, b"private process error"),
            (b'{"event":"complete"}\n', 0, b""),
            (b'"private process output"\n', 0, b""),
            (b"\xff", 0, b""),
        ):
            process = SimpleNamespace(
                stdin=io.BytesIO(), stdout=io.BytesIO(output), wait=lambda: status
            )
            with (
                self.subTest(output=output, status=status),
                self.assertRaisesRegex(ValueError, "Unexpected response") as failure,
            ):
                rust_git._ConsumerVerifier._run_session(
                    process, io.BytesIO(details), {"modes": []}, None, None
                )
            self.assertNotIn("private", str(failure.exception))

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
            f'[[package]]\nname = "{name}"\nversion = "1.0.0"\nsource = "{identity}"\n'
            for name in packages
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
        cargo, configure, log = self.fake_client_cargo(
            sources=dict.fromkeys(packages, identity) | {"paint": rust_git.PUBLIC_REGISTRY},
            modes={mode: selection.packages for mode, selection in modes.items()},
            manifest={
                "features": {"geometry": ["dep:rendering"], "raster": ["geometry"]},
                "dependencies": {
                    "recognition": {"git": GIT_URL, "rev": revision},
                    "rendering": {"git": GIT_URL, "rev": revision, "optional": True},
                },
            },
        )
        self.use_fake_cargo(cargo)

        def check(report, geometry_issue=None):
            configure(report=str(report), geometry_issue=geometry_issue, lock=lock.decode())
            self.cli(root, ["--evidence", str(report)], packages, rust_modes=modes)

        report = self.work / "features.json"
        check(report)
        self.assertEqual(
            self.cargo_actions(log), ["fetch", "metadata", "run"] + ["metadata", "run"] * 2
        )
        caches = {Path(command["cache"]) for command in self.cargo_commands(log)}
        self.assertEqual(len(caches), 1)
        self.assertFalse(any(cache.exists() for cache in caches))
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
            with self.subTest(issue=geometry_issue), self.assertRaisesRegex(ValueError, diagnostic):
                check(report, geometry_issue)
            self.assertEqual(self.cargo_actions(log), ["fetch", "metadata", "run", "metadata"])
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
            f'[[package]]\nname = "{name}"\nversion = "1.0.0"\nsource = "{identity}"\n'
            for name in packages
        ).encode()
        report = self.work / "evidence.json"
        cargo, configure, log = self.fake_client_cargo(
            sources=dict.fromkeys(packages, identity),
            fail_run=True,
        )
        configure(report=str(report))

        def preflight(command, *, cwd, env):
            self.prepare_verifier.assert_not_called()
            return self.rustc_preflight(command, cwd=cwd, env=env)

        self.use_fake_cargo(cargo, runner=preflight)
        with (
            patch.dict(os.environ, {"CARGO_HOME": "producer", "RUSTFLAGS": "producer"}),
            self.assertRaises(subprocess.CalledProcessError) as failure,
        ):
            self.cli(root, ["--language", "rust", "--evidence", str(report)], packages)
        self.assertEqual(failure.exception.returncode, 1)
        self.prepare_verifier.assert_called_once()
        helper_env = self.prepare_verifier.call_args.args[1]
        self.assertNotIn("CARGO_HOME", helper_env)
        self.assertNotIn("CARGO_TARGET_DIR", helper_env)
        self.assertEqual(helper_env["RUSTUP_AUTO_INSTALL"], "0")
        evidence = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(evidence["sdkTree"], tree)
        self.assertEqual(evidence["state"], "failed")
        self.assertEqual(evidence["rust"]["gitIdentity"], identity)
        self.assertEqual(evidence["rust"]["cargoLockSHA256"], hashlib.sha256(lock).hexdigest())
        self.assertEqual(self.cargo_actions(log), ["metadata", "run"])
        for command in self.cargo_commands(log):
            self.assertFalse(Path(command["cwd"]).parent.parent.exists())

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
        self.rust_fixture(root)
        sentinel = root / "producer"
        original = sentinel.read_bytes()
        revision = workspace._source_revision(root, None)
        report = self.work / "evidence.json"
        identity = git_package_identity(GIT_URL, revision[0])
        lock = f'[[package]]\nname = "configuration-storage"\nversion = "1.0.0"\nsource = "{identity}"\n'
        cargo, configure, log = self.fake_client_cargo(sources={"configuration-storage": identity})
        configure(report=str(report), occupy_metadata=str(sentinel), lock=lock)
        self.use_fake_cargo(cargo)
        with self.assertRaises(FileExistsError):
            self.cli(root, ["--language", "rust", "--evidence", str(report)])
        self.assertEqual(sentinel.read_bytes(), original)
        self.assertEqual(workspace._source_revision(root, None), revision)
        self.assertEqual(report.with_suffix(".Cargo.lock").read_bytes(), lock.encode())
        self.assertEqual(json.loads(report.read_bytes())["state"], "failed")
        self.assertEqual(self.cargo_actions(log), ["metadata"])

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

    def test_rust_consumer_rechecks_producer_with_one_tree_lookup(self):
        for change, diagnostic in (
            (None, None),
            ("dirty", "clean committed SDK"),
            ("moved", "source HEAD"),
        ):
            with self.subTest(change=change):
                root = self.repository(f"producer-{change}")
                report = self.work / f"consumer-{change}.json"

                def run_rust(root, work, git_url, packages, revision, tree, delivery, resolved):
                    resolved(
                        tree, git_package_identity(git_url, revision), b"", '{"packages": []}', 0
                    )
                    if change:
                        (root / "untracked").touch()
                    if change == "moved":
                        self.commit(root)
                    return "fixture passed\n"

                with (
                    patch.object(rust_git, "_run_rust", run_rust),
                    patch.object(workspace, "_git", wraps=workspace._git) as git,
                ):
                    arguments = ["--evidence", str(report)]
                    if diagnostic:
                        with self.assertRaisesRegex(ValueError, diagnostic):
                            self.cli(root, arguments)
                    else:
                        self.cli(root, arguments)
                tree_queries = [call for call in git.call_args_list if call.args[1] == "rev-parse"]
                self.assertEqual(len(tree_queries), 1)
                evidence = json.loads(report.read_bytes())
                self.assertEqual(evidence["state"], "failed" if diagnostic else "passed")

    def test_producer_requires_a_commit_before_delivery(self):
        root = self.directory("unborn")
        workspace._git(root, "init", "--quiet", "--initial-branch", "main")
        with self.assertRaisesRegex(ValueError, "clean committed SDK"):
            workspace._source_revision(root, None)

    def test_windows_consumer_uses_verified_native_and_emulated_environments(self):
        root = self.repository()
        self.rust_fixture(root)
        revision, _ = workspace._source_revision(root, None)
        identity = git_package_identity(GIT_URL, revision)
        lock = f'[[package]]\nname = "configuration-storage"\nsource = "{identity}"\n'.encode()
        metadata = '{"packages": []}\n'
        original = rust_git._run_rust
        linker = "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER"
        compiler = "CC_x86_64_pc_windows_msvc"
        selected_environment = {
            "PATH": os.environ["PATH"],
            "LIB": "prepared-msvc",
            "INCLUDE": "prepared-sdk",
            "USERPROFILE": "pinned-toolchains",
            "TEMP": "producer-temp",
            "CARGO_HOME": "producer-cache",
            "CARGO_TARGET_DIR": "producer-target",
            "GIT_CONFIG_GLOBAL": "producer-config",
            "GIT_ALLOW_PROTOCOL": "https",
            "GH_TOKEN": "producer-token",
            "RUSTFLAGS": "producer-flags",
            "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUNNER": "producer-runner",
            linker: "verified-link.exe",
            compiler: "verified-cl.exe",
        }

        def check_environment(env, work):
            self.assertEqual(env["RUSTUP_TOOLCHAIN"], "1.99.1")
            self.assertEqual(env["RUSTUP_AUTO_INSTALL"], "0")
            self.assertEqual(env["LIB"], "prepared-msvc")
            self.assertEqual(env["INCLUDE"], "prepared-sdk")
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "file")
            self.assertEqual(Path(env["GIT_CONFIG_GLOBAL"]), work / "gitconfig")
            self.assertEqual(Path(env["TEMP"]), work / "tmp")
            for name in ("GH_TOKEN", "RUSTFLAGS", "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUNNER"):
                self.assertNotIn(name, env)
            if reused:
                self.assertEqual(env[linker], selected_environment[linker])
                self.assertEqual(env[compiler], selected_environment[compiler])

        def msvc(architecture, *, environment, target_architecture):
            self.assertEqual((architecture, target_architecture), (host, target_arch))
            for variable in ("GIT_CONFIG_COUNT", "RUSTFLAGS", "CARGO_HOME"):
                self.assertNotIn(variable, environment)
            self.assertEqual(environment["USERPROFILE"], "pinned-toolchains")
            self.assertEqual(environment["TEMP"], environment["TMPDIR"])
            return dict(environment, LIB="prepared-msvc", INCLUDE="prepared-sdk"), None

        def rust(*args, **kwargs):
            def rustc(command, *, cwd, env):
                actions.append(command[1])
                check_environment(env, args[1])
                self.assertNotIn("CARGO_HOME", env)
                if command[1] == "-vV":
                    return SimpleNamespace(
                        stdout=f"release: 1.99.1\nhost: {windows.MSVC_TARGETS[host]}\n"
                    )
                self.assertEqual(command[1:], ["--print", "target-libdir", "--target", target])
                return SimpleNamespace(stdout=str(stdlib))

            return original(*args, runner=rustc, **kwargs)

        def run_native(verifier, request, *, resolved, mode_completed):
            actions.append("native")
            work = verifier.cwd
            self.assertEqual(request["platform"], target)
            self.assertEqual(request["target"], target)
            self.assertEqual(request["delivery"]["revision"], revision)
            self.assertEqual(
                request["delivery"]["pins"]["git"], {"configuration-storage": identity}
            )
            env = request["environment"]
            check_environment(env, work)
            self.assertNotIn("CARGO_HOME", env)
            self.assertNotIn("CARGO_TARGET_DIR", env)
            self.assertFalse((work / "cargo-home").exists())
            self.assertFalse((work / "target").exists())
            resolved(None, lock, metadata, 1, None)
            self.assertEqual(report.with_suffix(".Cargo.lock").read_bytes(), lock)
            self.assertEqual(
                report.with_suffix(".cargo-metadata.json").read_bytes(), metadata.encode()
            )
            return "Installed fixture passed\n"

        stdlib = self.directory("target-library")
        stdlib_file = stdlib / "libstd-fixture.rlib"
        for index, (host, target_arch, prepared, reused, failure) in enumerate(
            (
                ("x64", "x64", True, False, None),
                ("arm64", "arm64", True, False, None),
                ("arm64", "x64", True, False, None),
                ("arm64", "x64", True, True, None),
                ("arm64", "x64", False, False, "Install the pinned Rust standard library"),
                (
                    "x64",
                    "arm64",
                    True,
                    False,
                    "Select the native Windows Rust target or x64 on ARM64",
                ),
            )
        ):
            target = windows.MSVC_TARGETS[target_arch]
            report = self.work / f"windows-consumer-{index}.json"
            actions = []
            if prepared:
                stdlib_file.touch()
            else:
                stdlib_file.unlink()
            with (
                self.subTest(host=host, target=target_arch, prepared=prepared, reused=reused),
                patch.object(sys, "platform", "win32"),
                patch.object(windows, "host_architecture", return_value=host),
                patch.object(windows, "native_msvc_environment", side_effect=msvc) as discovery,
                patch.object(rust_git, "_run_rust", side_effect=rust),
                patch.object(rust_git._ConsumerVerifier, "run", run_native),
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
                if reused:
                    self.cli(root, arguments, _msvc_environment=selected_environment)
                elif failure:
                    with self.assertRaisesRegex(ValueError, failure):
                        self.cli(root, arguments)
                else:
                    self.cli(root, arguments)
            if reused or (host, target_arch) == ("x64", "arm64"):
                discovery.assert_not_called()
            else:
                discovery.assert_called_once()
            evidence = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(evidence["state"], "failed" if failure else "passed")
            if failure:
                self.assertNotIn("rust", evidence)
                self.assertEqual(actions, ["-vV", "--print"] if not prepared else [])
                continue
            self.assertEqual(evidence["rust"]["host"], windows.MSVC_TARGETS[host])
            self.assertEqual(evidence["rust"]["target"], target)
            self.assertEqual(
                evidence["rust"]["execution"], "emulated" if host != target_arch else "native"
            )
            self.assertEqual(evidence["rust"]["runtimeOutput"], "Installed fixture passed\n")
            self.assertEqual(
                actions, ["-vV"] + (["--print"] if host != target_arch else []) + ["native"]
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
        self.prepare_verifier.assert_not_called()
