"""Build and run a Rust client from a completely delivered Git revision."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path

from .. import artifacts, cargo_tools, windows
from ..cargo import _notice_environment, git_metadata_environment, git_package_identity
from ..git_context import source_url
from ..registry_sources import cargo_metadata_request
from .workspace import _environment, _run

_REVISION = re.compile(r"[a-f0-9]{40}")
PUBLIC_REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
DEFAULT_FIXTURE_MANIFEST = """\
[package]
name = "sdk-rust-consumer"
version = "0.0.0"
edition = "2024"
publish = false

[workspace]
"""


@dataclass(frozen=True)
class ConsumerMode:
    features: tuple[str, ...]
    packages: tuple[str, ...]
    required_packages: tuple[str, ...] = ()
    excluded_packages: tuple[str, ...] = ()
    required_features: tuple[tuple[str, str], ...] = ()
    excluded_features: tuple[tuple[str, str], ...] = ()
    excluded_package_affixes: tuple[tuple[str, str], ...] = ()


def _extra_dependencies(spec, git_url, packages):
    source_url(git_url)
    if spec is None:
        return {}
    if not isinstance(spec, dict):
        raise ValueError("Specify additional SDK Git dependencies by package name")
    repositories = {}
    for name, pin in spec.items():
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]+", name)
            or name in packages
            or not isinstance(pin, dict)
            or set(pin) != {"git", "rev"}
            or not isinstance(pin["rev"], str)
            or not _REVISION.fullmatch(pin["rev"])
        ):
            raise ValueError(
                "The additional SDK Git dependency needs a unique package and full revision"
            )
        url = source_url(pin["git"])
        if url == git_url:
            raise ValueError("The additional SDK Git dependency duplicates the producer repository")
        if repositories.setdefault(url, pin["rev"]) != pin["rev"]:
            raise ValueError("Each SDK Git URL needs one exact revision")
    return spec


def _dependency_pins(dependencies):
    return {pin["git"]: pin["rev"] for pin in dependencies.values()}


def _local_dependency_sources(arguments, repositories):
    sources = {}
    for argument in arguments:
        repository, separator, path = argument.partition("=")
        if not separator or not path or repository not in repositories or repository in sources:
            raise ValueError("Supply each SDK Git source once as HTTPS_URL=PATH")
        sources[repository] = Path(path)
    if sources.keys() != repositories.keys():
        raise ValueError("Supply each SDK Git source once as HTTPS_URL=PATH")
    return sources


def _registry_dependencies(spec):
    """Check the shape needed to send registry declarations to the verifier."""
    if spec is None:
        return {}
    if not isinstance(spec, dict):
        raise ValueError("Specify pinned Cargo registry dependencies by package name")
    for name, pin in spec.items():
        if (
            not isinstance(name, str)
            or not isinstance(pin, dict)
            or set(pin) != {"version", "features"}
            or not isinstance(pin["version"], str)
            or not isinstance(pin["features"], list)
            or not all(isinstance(feature, str) for feature in pin["features"])
        ):
            raise ValueError(
                "The public registry dependency needs an exact version and explicit features"
            )
    return spec


def _host_mirror(url, work, env):
    """Import only an exact local rewrite from the host's explicitly selected Git file."""
    config = Path(os.environ.get("GIT_CONFIG_GLOBAL", ""))
    if (
        not config.is_absolute()
        or config.anchor.startswith(("//", "\\\\"))
        or config.is_symlink()
        or not config.is_file()
    ):
        raise ValueError("Supply a local Git mirror with --git-dependency-source")
    mapping = subprocess.run(
        [
            "git",
            "config",
            "--file",
            str(config),
            "--no-includes",
            "--null",
            "--name-only",
            "--fixed-value",
            "--get-regexp",
            r"^url\..*\.insteadof$",
            url,
        ],
        cwd=work,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    keys = mapping.stdout.split(b"\0")
    if mapping.returncode or len(keys) != 2 or keys[1] or not keys[0].startswith(b"url.file:///"):
        raise ValueError(f"Expected one exact local Git mirror for {url}")
    uri = os.fsdecode(keys[0]).removeprefix("url.").removesuffix(".insteadof")
    # Git's file transport treats literal '?' and '#' as filename characters.
    path = Path.from_uri(uri.replace("?", "%3F").replace("#", "%23"))
    if path.anchor.startswith(("//", "\\\\")) or path.is_symlink() or not path.is_dir():
        raise ValueError("The host Git mirror must be a local directory")
    return path


def _rust_manifest_header(fixture):
    template = fixture / "Cargo.toml.in"
    if template.is_symlink() or (template.exists() and not template.is_file()):
        raise ValueError("Expected an ordinary Rust fixture manifest template")
    header = DEFAULT_FIXTURE_MANIFEST
    if template.is_file():
        header = template.read_text(encoding="utf-8")
        manifest = tomllib.loads(header)
        package, scope = manifest.get("package"), manifest.get("workspace")
        if (
            manifest.keys() - {"package", "workspace", "features", "bin", "lib"}
            or not isinstance(package, dict)
            or "workspace" in package
            or not isinstance(scope, dict)
            or scope.keys() - {"resolver"}
        ):
            raise ValueError(
                "The Rust fixture template may declare its own package, workspace, features and targets; "
                "SDK Tooling generates all dependencies"
            )
    return header.rstrip()


class ConsumerPreparationError(ValueError):
    """The pinned registry verifier could not be built offline."""


class _ConsumerVerifier:
    def __init__(self, executable, cwd, env):
        self.executable = executable
        self.cwd = cwd
        self.env = env
        self._digest = artifacts.file_sha256(executable)

    def _verify_executable(self):
        if (
            self.executable.resolve() != self.executable
            or not self.executable.is_file()
            or artifacts.file_sha256(self.executable) != self._digest
        ):
            raise ValueError("The compiled installed-consumer verifier changed during inspection")

    def run(self, request, *, resolved, mode_completed):
        self._verify_executable()
        try:
            with tempfile.TemporaryFile() as diagnostics:
                try:
                    process = subprocess.Popen(
                        [self.executable, "installed-consumer-run"],
                        cwd=self.cwd,
                        env=self.env,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=diagnostics,
                    )
                except OSError:
                    raise ValueError("Cannot run the installed Rust consumer") from None
                with process:
                    try:
                        return self._run_session(
                            process, diagnostics, request, resolved, mode_completed
                        )
                    except BaseException:
                        # At an evidence checkpoint the helper cannot launch the next command.
                        if process.poll() is None:
                            process.kill()
                        raise
        finally:
            self._verify_executable()

    @staticmethod
    def _run_session(process, diagnostics, request, resolved, mode_completed):
        process.stdin.write(json.dumps(request, default=str).encode() + b"\n")
        process.stdin.flush()
        lock = None
        outputs = {}
        complete = False
        for line in process.stdout:
            try:
                progress = json.loads(line)
                event = progress["event"]
            except (ValueError, TypeError, KeyError):
                raise ValueError("Unexpected response from the installed Rust consumer") from None
            if event == "prepared":
                delivery = request["delivery"]
                if delivery["inherited_notice"] is not None:
                    package, directory = delivery["inherited_notice"]
                    revision = delivery["dependencies"][package]["rev"]
                    print(f"Inherited Git notice {directory} matches {package} at {revision}.")
            elif event == "complete":
                complete = True
                break
            elif event == "command-failed":
                for stream in ("stdout", "stderr"):
                    print(progress[stream], end="", file=sys.stderr)
                raise subprocess.CalledProcessError(
                    progress["returncode"],
                    progress["command"],
                    output=progress["stdout"],
                    stderr=progress["stderr"],
                )
            elif event == "resolved":
                if progress["lock"] is not None:
                    lock = progress["lock"].encode("utf-8")
                resolved(
                    progress["mode"],
                    lock,
                    progress["metadata"],
                    progress["package_count"],
                    progress["normal_dependencies"],
                )
            elif event == "runtime":
                mode = progress["mode"]
                outputs[mode] = progress["output"]
                if mode is not None:
                    mode_completed(mode, outputs[mode])
            else:
                raise ValueError("Unexpected installed Rust consumer progress")
            process.stdin.write(b"ok\n")
            process.stdin.flush()
        process.stdin.close()
        pending = process.stdout.read()
        status = process.wait()
        diagnostics.seek(0)
        details = diagnostics.read().decode("utf-8", errors="replace").strip()
        if status == 2 and details:
            raise ValueError(details)
        expected = [mode["name"] for mode in request["modes"]] or [None]
        if status or details or pending or not complete or list(outputs) != expected:
            raise ValueError("Unexpected response from the installed Rust consumer")
        return outputs if request["modes"] else outputs[None]


def _prepare_consumer_verifier(work, env, target=None, *, executable=None, target_dir=None):
    """Use the prepared host Cargo cache before creating the fixture's private cache."""
    helper_env = _notice_environment(env, offline=True)
    if "CARGO_HOME" in os.environ:
        helper_env["CARGO_HOME"] = os.environ["CARGO_HOME"]
    if executable is None:
        try:
            executable = cargo_tools.build_executable(
                work,
                "cargo-registry",
                "sdk-cargo-registry",
                env=helper_env,
                target=target or "host-tuple",
                target_dir=target_dir or work / "inspection-target",
                stderr=subprocess.PIPE,
            )
        except subprocess.CalledProcessError as error:
            diagnostics = (error.stderr or b"").decode("utf-8", errors="replace").strip()
            if diagnostics and "offline mode" not in diagnostics:
                raise ConsumerPreparationError(diagnostics) from None
            manifest = cargo_tools.manifest_path("cargo-registry")
            raise ConsumerPreparationError(
                "Cannot build the installed-consumer verifier offline. Prepare the selected "
                f'Tooling revision with cargo fetch --locked --manifest-path "{manifest}"'
            ) from None
        if target:
            architecture = next(
                key for key, value in windows.MSVC_TARGETS.items() if value == target
            )
            windows.require_pe_machine(executable, architecture)
        if target_dir is not None:
            staged = work / executable.name
            artifacts.stage_file(executable, staged)
            shutil.copymode(executable, staged)
            executable = staged
    # Notice checks inspect the producer's worktree with its existing Git ignore policy.
    helper_env.pop("XDG_CONFIG_HOME", None)
    if "XDG_CONFIG_HOME" in os.environ:
        helper_env["XDG_CONFIG_HOME"] = os.environ["XDG_CONFIG_HOME"]
    return _ConsumerVerifier(executable, work, helper_env)


def _run_rust(
    root,
    work,
    git_url,
    packages,
    revision,
    tree,
    delivery,
    resolved,
    runner=None,
    *,
    dependencies=None,
    dependency_sources=None,
    git_dependencies_from_lock=False,
    inherited_notice=None,
    modes=None,
    mode_completed=None,
    registry_dependencies=None,
    windows_architecture=None,
    _msvc_environment=None,
    _registry_executable=None,
):
    run = runner or _run
    target = windows.MSVC_TARGETS.get(windows_architecture)
    dependencies = dependencies or {}
    require_dependency_head = dependency_sources is None
    env = _environment(
        work, windows_architecture=windows_architecture, _msvc_environment=_msvc_environment
    )
    windows_host = None
    rustc = "rustc"
    if windows_architecture:
        windows_host = windows.host_architecture()
        if not windows.supports_target(windows_host, windows_architecture):
            raise ValueError("Select the native Windows Rust target or x64 on ARM64")
        if _msvc_environment is None:
            env, _ = windows.native_msvc_environment(
                windows_host, environment=env, target_architecture=windows_architecture
            )
        else:
            suffix = target.replace("-", "_")
            linker = f"CARGO_TARGET_{suffix.upper()}_LINKER"
            env[linker] = _msvc_environment[linker]
            if windows_host != windows_architecture:
                compiler = f"CC_{suffix}"
                env[compiler] = _msvc_environment[compiler]
        rustc = shutil.which(rustc, path=env["PATH"])
        if not rustc:
            raise ValueError("Select the SDK's Rust compiler before running the Rust consumer")
        rustc = str(Path(rustc).absolute())
        env["RUSTC"] = rustc
    env["RUSTUP_TOOLCHAIN"] = tomllib.loads(
        (root / "rust-toolchain.toml").read_text(encoding="utf-8")
    )["toolchain"]["channel"]
    cargo = shutil.which("cargo", path=env["PATH"])
    if not cargo:
        raise ValueError("Select the SDK's Rust toolchain before running the Rust consumer")
    env.update(RUSTUP_AUTO_INSTALL="0", MISE_AUTO_INSTALL="0")
    version = run([rustc, "-vV"], cwd=work, env=env).stdout.splitlines()
    if f"release: {env['RUSTUP_TOOLCHAIN']}" not in version:
        raise ValueError("The prepared Rust compiler differs from the SDK pin")
    host_target = None
    if modes or target:
        host_target = next(
            (line.removeprefix("host: ") for line in version if line.startswith("host: ")), None
        )
        if not host_target or (target and host_target != windows.MSVC_TARGETS[windows_host]):
            raise ValueError("The Rust compiler host must match the native Windows host")
    if target and target != host_target:
        windows.require_rust_target_stdlib(
            run(
                [rustc, "--print", "target-libdir", "--target", target], cwd=work, env=env
            ).stdout.strip(),
            target,
        )
    cache = root / "target" / "sdk-tooling"
    verifier = _prepare_consumer_verifier(
        work,
        env,
        target,
        executable=_registry_executable,
        target_dir=cache if cache.is_dir() and cache.resolve() == cache else None,
    )
    locked = None
    if require_dependency_head and git_dependencies_from_lock and dependencies:
        # Inspect the prepared producer cache before isolating the client's Cargo home.
        inspection_env = dict(os.environ) | {
            key: value
            for key, value in env.items()
            if not key.startswith("GIT_") and key != "XDG_CONFIG_HOME"
        }
        locked = {
            "cargo_metadata": cargo_metadata_request(
                root, None, git_metadata_environment(inspection_env)
            ),
            "target": target or "host-tuple",
        }
    elif require_dependency_head:
        dependency_sources = {
            url: _host_mirror(url, work, env) for url in sorted(_dependency_pins(dependencies))
        }
    fixture = root / "fixtures/consumers/rust"
    client = work / "client"
    client.mkdir()
    shutil.copytree(fixture / "src", client / "src")
    (client / "Cargo.toml").write_text(_rust_manifest_header(fixture), encoding="utf-8")
    expected = git_package_identity(git_url, revision)
    pins = {
        "git": dict.fromkeys(packages, expected)
        | {
            name: git_package_identity(pin["git"], pin["rev"]) for name, pin in dependencies.items()
        },
        "registry": registry_dependencies or {},
    }
    optional = {
        name
        for name in packages
        if modes and any(name not in selection.packages for selection in modes.values())
    }
    delivery = dict(
        producer_root=root,
        source=Path(delivery).resolve(strict=True),
        url=git_url,
        revision=revision,
        tree=tree,
        dependencies=dependencies,
        dependency_sources=(
            None
            if dependency_sources is None
            else {url: path.resolve(strict=True) for url, path in dependency_sources.items()}
        ),
        require_dependency_head=require_dependency_head,
        locked=locked,
        inherited_notice=inherited_notice,
        work_uri=work.as_uri(),
        pins=pins,
        optional=sorted(optional),
    )
    selections = []
    for name, selection in (modes or {}).items():
        graph = asdict(selection)
        features = graph.pop("features")
        graph["public_packages"] = packages
        selections.append({"name": name, "features": features, "graph": graph})
    host_evidence = {"windows_host": windows_host} if windows_host else {}

    def retain_resolution(mode, lock, metadata, package_count, normal_dependencies):
        resolved(
            tree,
            expected,
            lock,
            metadata,
            package_count,
            mode=mode,
            normal_dependencies=normal_dependencies,
            **host_evidence,
        )

    return verifier.run(
        dict(
            delivery=delivery,
            cargo=cargo,
            environment=env,
            platform=target or host_target,
            target=target,
            modes=selections,
        ),
        resolved=retain_resolution,
        mode_completed=mode_completed or (lambda _mode, _output: None),
    )
