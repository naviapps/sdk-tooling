"""Build and run a Rust client from a completely delivered Git revision."""

import json
import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path

from .. import artifacts, cargo_tools, windows
from ..cargo import (
    _notice_environment,
    git_package_identity,
    locked_git_checkouts,
    verify_inherited_notice_tree,
)
from ..git_context import source_url
from .workspace import _environment, _git, _run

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


def _prepare_git_delivery(
    source, work, env, git_url, revision, tree, *, name="sdk.git", require_head=False
):
    source = Path(source).resolve(strict=True)
    if not (source.is_dir() or source.is_file()):
        raise ValueError("Git delivery requires a local repository or bundle")
    if source.is_dir() and _git(source, "rev-parse", "--is-shallow-repository", env=env) == "true":
        raise ValueError("A shallow Git source needs a complete local mirror or bundle")
    mirror = work / name
    _git(work, "clone", "--bare", "--no-local", "--", str(source), str(mirror), env=env)
    objects = [revision + "^{commit}", revision + "^{tree}"]
    if require_head:
        objects.append("HEAD^{commit}")
    shallow, actual_revision, actual_tree, *head = _git(
        mirror, "rev-parse", "--is-shallow-repository", *objects, env=env
    ).splitlines()
    if shallow != "false":
        raise ValueError("The local Git delivery must contain complete history")
    _git(mirror, "fsck", "--full", "--no-reflogs", env=env)
    if actual_revision != revision or (tree is not None and actual_tree != tree):
        raise ValueError("The local Git delivery differs from the clean producer commit/tree")
    if require_head and head != [revision]:
        raise ValueError("The local Git mirror HEAD differs from the SDK Git pin")
    with Path(env["GIT_CONFIG_GLOBAL"]).open("a", encoding="utf-8") as configuration:
        configuration.write(f'[url "{mirror.as_uri()}"]\n  insteadOf = {git_url}\n')
    return mirror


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


def _rust_manifest(fixture, verifier, pins, *, optional=()):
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
    generated = verifier("fixture-dependencies", pins=pins, optional=sorted(optional))
    return f"{header.rstrip()}\n\n{generated}"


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

    def __call__(self, operation, **request):
        self._verify_executable()
        try:
            result = subprocess.run(
                [self.executable, "installed-consumer"],
                input=json.dumps({"operation": operation, **request}, default=str).encode(),
                cwd=self.cwd,
                env=self.env,
                capture_output=True,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("Cannot run the installed-consumer verifier") from None
        self._verify_executable()
        if result.returncode == 2 and result.stderr and not result.stdout:
            raise ValueError(result.stderr.decode("utf-8", errors="replace").strip())
        if not result.returncode and not result.stderr:
            try:
                response = json.loads(result.stdout)
            except ValueError:
                pass
            else:
                if operation == "verify":
                    expected = dict if "metadata" in request else type(None)
                    if isinstance(response, expected):
                        return response
                elif isinstance(response, str) and response and "\0" not in response:
                    return response
        raise ValueError("Unexpected response from the installed-consumer verifier")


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
    return _ConsumerVerifier(executable, work, helper_env)


def _run_windows_rust_client(run, command, *, cwd, env, binary, target, runtime_dir, verifier):
    result = run(
        [*command, "--bin", binary["name"], "--message-format=json-render-diagnostics"],
        cwd=cwd,
        env=env,
    )
    executable = verifier(
        "select-executable",
        target_directory=env["CARGO_TARGET_DIR"],
        target=target,
        binary=binary,
        messages=result.stdout,
    )
    return run([executable, str(runtime_dir)], cwd=cwd, env=env).stdout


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
    # Check producer cleanliness with its host Git ignores. The client's Cargo cache
    # and Git configuration continue to use the isolated workspace.
    inspection_env = dict(os.environ) | {
        key: value
        for key, value in env.items()
        if not key.startswith("GIT_") and key != "XDG_CONFIG_HOME"
    }
    cache = root / "target" / "sdk-tooling"
    verifier = _prepare_consumer_verifier(
        work,
        env.copy(),
        target,
        executable=_registry_executable,
        target_dir=cache if cache.is_dir() and cache.resolve() == cache else None,
    )
    if require_dependency_head and git_dependencies_from_lock:
        dependency_sources = locked_git_checkouts(
            root,
            dependencies,
            target=target or "host-tuple",
            environment=inspection_env,
            executable=verifier.executable,
        )
    cargo_home = work / "cargo-home"
    cargo_home.mkdir()
    env.update(
        CARGO_HOME=str(cargo_home),
        CARGO_TARGET_DIR=str(work / "target"),
        CARGO_NET_GIT_FETCH_WITH_CLI="true",
    )
    fixture = root / "fixtures/consumers/rust"
    client = work / "client"
    client.mkdir()
    shutil.copytree(fixture / "src", client / "src")
    expected = git_package_identity(git_url, revision)
    pins = {
        "git": dict.fromkeys(packages, expected)
        | {
            name: git_package_identity(pin["git"], pin["rev"])
            for name, pin in (dependencies or {}).items()
        },
        "registry": registry_dependencies or {},
    }
    optional = {
        name
        for name in packages
        if modes and any(name not in selection.packages for selection in modes.values())
    }
    (client / "Cargo.toml").write_text(
        _rust_manifest(fixture, verifier, pins, optional=optional), encoding="utf-8"
    )
    _prepare_git_delivery(delivery, work, env, git_url, revision, tree)
    if dependencies:
        repositories = _dependency_pins(dependencies)
        used = [Path(delivery)]
        for index, (url, pin) in enumerate(sorted(repositories.items())):
            source = (
                _host_mirror(url, work, env)
                if dependency_sources is None
                else dependency_sources[url]
            )
            if any(source.samefile(path) for path in used):
                raise ValueError("Each SDK Git repository requires a distinct delivery")
            used.append(source)
            mirror = _prepare_git_delivery(
                source,
                work,
                env,
                url,
                pin,
                None,
                name=f"dependency-{index}.git",
                require_head=require_dependency_head,
            )
            if inherited_notice is not None:
                package, directory = inherited_notice
                if url == dependencies[package]["git"]:
                    verify_inherited_notice_tree(
                        root,
                        revision,
                        mirror,
                        pin,
                        directory,
                        environment=inspection_env,
                        target=target or "host-tuple",
                        executable=verifier.executable,
                    )
                    print(f"Inherited Git notice {directory} matches {package} at {pin}.")
    target_flags = ["--target", target] if target else []
    platform = target or host_target
    metadata_command = [cargo, "metadata", "--format-version", "1"]
    if platform:
        metadata_command.extend(("--filter-platform", platform))
    if modes:
        # Resolve one lockfile covering the feature selections before checking each mode.
        run([cargo, "fetch", *target_flags], cwd=client, env=env)
        default_metadata = None
    else:
        # One metadata command writes the complete lockfile and fetches the selected graph.
        default_metadata = run(metadata_command, cwd=client, env=env).stdout
    lock = (client / "Cargo.lock").read_bytes()
    lock_text = lock.decode("utf-8")
    if modes:
        verifier("verify", pins=pins, lock=lock_text, windows=False)
    owned = work / "files"
    owned.mkdir()
    outputs = {}
    host_evidence = {"windows_host": windows_host} if windows_host else {}
    for mode, selection in (modes or {None: ConsumerMode((), packages)}).items():
        flags = ["--no-default-features"] if mode else []
        if selection.features:
            flags.extend(("--features", ",".join(selection.features)))
        metadata_output = default_metadata
        if metadata_output is None:
            metadata_output = run(
                [*metadata_command, "--locked", "--offline", *flags],
                cwd=client,
                env=env,
            ).stdout
        graph = None
        if mode:
            graph = asdict(selection)
            del graph["features"]
            graph["public_packages"] = packages
        admission = verifier(
            "verify",
            pins=pins,
            lock=lock_text if default_metadata is not None else None,
            metadata=metadata_output,
            roots=(client, cargo_home),
            mode=graph,
            windows=bool(target),
        )
        resolved(
            tree,
            expected,
            lock,
            metadata_output,
            admission["package_count"],
            mode=mode,
            normal_dependencies=admission["normal_dependencies"],
            **host_evidence,
        )
        if admission["graph_error"]:
            raise ValueError(admission["graph_error"])
        files_for_mode = owned / mode if mode else owned
        if mode:
            files_for_mode.mkdir()
        locked = ["--locked", "--offline", *target_flags, *flags]
        if windows_architecture:
            # Keep admitted metadata even when no fixture binary can be selected.
            binary = admission["binary"]
            if not binary:
                raise ValueError("Select the external Rust fixture binary with default-run")
            output = _run_windows_rust_client(
                run,
                [cargo, "build", *locked],
                cwd=client,
                env=env,
                binary=binary,
                target=target,
                runtime_dir=files_for_mode,
                verifier=verifier,
            )
        else:
            output = run(
                [cargo, "run", *locked, "--", str(files_for_mode)], cwd=client, env=env
            ).stdout
        if mode and mode_completed:
            mode_completed(mode, output)
        outputs[mode] = output
    return outputs if modes else outputs[None]
