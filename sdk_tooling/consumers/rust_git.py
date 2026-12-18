"""Build and run a Rust client from a completely delivered Git revision."""

import json
import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .. import cargo_tools, windows
from ..cargo import git_package_identity, locked_git_checkouts, verify_inherited_notice_tree
from ..cargo_build import completed_artifacts
from ..git_context import source_url
from ..rust_tools import PE_HEADER_SOURCE, standalone_tool_with_modules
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


class _NormalGraphError(ValueError):
    """The verifier admitted the package identities and rejected the normal graph."""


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


def _rust_manifest(fixture, verifier, records, *, registry=None):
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
    features = [
        ("registry-feature", name, feature, "")
        for name, pin in (registry or {}).items()
        for feature in pin["features"]
    ]
    generated = verifier(
        "fixture-dependencies",
        [field for row in (*records, *features) for field in row],
        selects=True,
    )
    return f"{header.rstrip()}\n\n{generated}"


def _prepare_identity_verifier(work, rustc, env, target=None):
    """Compile the immutable tooling source before creating the client's Cargo home."""
    source_root = cargo_tools.source_root()
    source = source_root / "crates/cargo-consumer-identity/src/main.rs"
    executable = work / (
        "sdk-cargo-consumer-identity.exe" if os.name == "nt" else "sdk-cargo-consumer-identity"
    )

    def validate_executable(path):
        if target:
            architecture = next(
                key for key, value in windows.MSVC_TARGETS.items() if value == target
            )
            windows.require_pe_machine(path, architecture)

    tool, _ = standalone_tool_with_modules(
        source,
        executable,
        (("pe_header", source_root / PE_HEADER_SOURCE),),
        label="installed-consumer identity verifier",
        cwd=work,
        env=env,
        rustc=rustc,
        target=target,
        validate_executable=validate_executable,
    )
    tool.prepare()

    def request(operation, fields, *, selects=False):
        if any("\0" in field for field in fields):
            raise ValueError("Invalid Cargo package evidence record")
        try:
            result = tool.run(operation, input_bytes="\0".join(fields).encode("utf-8"))
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("Cannot run the installed-consumer identity verifier") from None
        if result.stderr and not result.stdout:
            diagnostic = (
                result.stderr.decode("utf-8", errors="replace").strip()
                or "Cargo package evidence verification failed"
            )
            if result.returncode == 2:
                raise ValueError(diagnostic)
            if result.returncode == 3 and operation.endswith(" mode"):
                raise _NormalGraphError(diagnostic)
        if (
            result.returncode
            or result.stderr
            or bool(result.stdout) != selects
            or b"\0" in result.stdout
        ):
            raise ValueError("Unexpected response from the installed-consumer identity verifier")
        try:
            return result.stdout.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(
                "Unexpected response from the installed-consumer identity verifier"
            ) from None

    return request


def _dependency_records(packages, expected, *, dependencies=None, optional=(), registry=None):
    records = [
        (
            "git",
            name,
            source,
            "optional" if name in optional and name not in (dependencies or {}) else "",
        )
        for name, source in (dict.fromkeys(packages, expected) | (dependencies or {})).items()
    ]
    records.extend(
        ("registry", name, PUBLIC_REGISTRY, pin["version"])
        for name, pin in (registry or {}).items()
    )
    return records


def _package_fields(
    entries, *, kind="package", include_manifest=False, include_id=False, binary_root=None
):
    for entry in entries:
        yield from (
            kind,
            entry["name"],
            entry.get("source") or "",
            entry.get("version") or "",
            entry["manifest_path"] if include_manifest else "",
        )
        if include_id:
            package_id = entry.get("id")
            yield package_id if isinstance(package_id, str) and "\0" not in package_id else ""
        if binary_root and entry.get("id") == binary_root:
            yield from ("fixture", entry.get("default_run") or "", "", "", "")
            for target in entry.get("targets", ()):
                if "bin" in target["kind"]:
                    yield from ("bin", target["name"], "", "", "")


def _verify_packages(
    verifier,
    entries,
    packages,
    expected,
    *,
    roots=(),
    dependencies=None,
    optional=(),
    registry=None,
    binary_root=None,
    graph=(),
    locked_packages=None,
):
    evidence = list(map(str, roots))
    for record in _dependency_records(
        packages, expected, dependencies=dependencies, optional=optional, registry=registry
    ):
        evidence.extend((*record, ""))
    evidence.extend(
        _package_fields(
            entries, include_manifest=bool(roots), include_id=bool(graph), binary_root=binary_root
        )
    )
    operation = "Cargo metadata" if roots else "Cargo.lock"
    if locked_packages is not None:
        operation = "Cargo.lock and metadata"
        evidence.extend(_package_fields(locked_packages, kind="locked-package"))
    if binary_root is not None:
        operation = f"Windows {operation}"
    if graph:
        operation += " mode"
        evidence.extend(graph)
    if binary_root is None and not graph:
        verifier(operation, evidence)
        return None, None
    selection = verifier(operation, evidence, selects=True)
    if not selection.startswith("="):
        raise ValueError("Unexpected response from the installed-consumer identity verifier")
    if not graph:
        return selection[1:], None
    dependencies, separator, binary = selection[1:].partition("\n\n")
    if not separator:
        raise ValueError("Unexpected response from the installed-consumer identity verifier")
    return binary, dependencies.splitlines()


def _normal_graph_fields(metadata, public, mode):
    resolve = metadata.get("resolve") or {}
    records = []
    for node in resolve.get("nodes", ()):
        records.append(("node", node["id"], "", ""))
        records.extend(("feature", node["id"], feature, "") for feature in node["features"])
        records.extend(
            ("edge", node["id"], edge["pkg"], kind["kind"] or "")
            for edge in node["deps"]
            for kind in edge["dep_kinds"]
        )
    records.extend(("public-package", name, "", "") for name in public)
    records.extend(
        ("require-package", name, "", "") for name in (*mode.packages, *mode.required_packages)
    )
    records.extend(("exclude-package", name, "", "") for name in mode.excluded_packages)
    records.extend(
        ("require-feature", name, feature, "") for name, feature in mode.required_features
    )
    records.extend(
        ("exclude-feature", name, feature, "") for name, feature in mode.excluded_features
    )
    records.extend(
        ("exclude-package-affixes", prefix, suffix, "")
        for prefix, suffix in mode.excluded_package_affixes
    )
    return ["normal-graph", resolve.get("root") or "", *(value for row in records for value in row)]


def _run_windows_rust_client(
    run, command, *, cwd, env, package_id, binary, architecture, runtime_dir, verifier
):
    result = run(
        [*command, "--bin", binary, "--message-format=json-render-diagnostics"], cwd=cwd, env=env
    )
    fields = [env["CARGO_TARGET_DIR"], windows.MSVC_TARGETS[architecture], package_id, binary]
    for message in completed_artifacts(result.stdout):
        target = message["target"]
        fields.extend(
            (
                message["package_id"],
                target["name"],
                "bin" if "bin" in target["kind"] else "",
                message.get("executable") or "",
            )
        )
    executable = Path(verifier("select-executable", fields, selects=True))
    return run([str(executable), str(runtime_dir)], cwd=cwd, env=env).stdout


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
    if modes or target:
        env["RUSTUP_AUTO_INSTALL"] = "0"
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
    inspection_build = work / "inspection-target"
    if require_dependency_head and git_dependencies_from_lock:
        dependency_sources = locked_git_checkouts(
            root,
            dependencies,
            target=target or "host-tuple",
            environment=inspection_env,
            target_dir=inspection_build,
        )
    verifier = _prepare_identity_verifier(work, rustc, env.copy(), target)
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
    extra_identities = {
        name: git_package_identity(pin["git"], pin["rev"])
        for name, pin in (dependencies or {}).items()
    }
    optional = {
        name
        for name in packages
        if modes and any(name not in selection.packages for selection in modes.values())
    }
    records = _dependency_records(
        packages,
        expected,
        dependencies=extra_identities,
        registry=registry_dependencies,
        optional=optional,
    )
    (client / "Cargo.toml").write_text(
        _rust_manifest(fixture, verifier, records, registry=registry_dependencies),
        encoding="utf-8",
    )
    _prepare_git_delivery(delivery, work, env, git_url, revision, tree)
    if dependencies:
        pins = _dependency_pins(dependencies)
        used = [Path(delivery)]
        for index, (url, pin) in enumerate(sorted(pins.items())):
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
                        target_dir=inspection_build,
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
    locked_packages = tomllib.loads(lock.decode())["package"]
    if modes:
        _verify_packages(
            verifier,
            locked_packages,
            packages,
            expected,
            dependencies=extra_identities,
            registry=registry_dependencies,
        )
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
        metadata = json.loads(metadata_output)
        graph = ()
        if mode:
            try:
                graph = _normal_graph_fields(metadata, packages, selection)
                if any(not isinstance(field, str) or "\0" in field for field in graph):
                    raise ValueError("Invalid Cargo normal graph record")
            except (AttributeError, KeyError, TypeError, ValueError):
                # The verifier can still admit identities before rejecting the graph.
                graph = ("normal-graph", "", "invalid", "", "", "")
        package_id = None
        if target:
            package_id = graph[1] if graph else ((metadata.get("resolve") or {}).get("root") or "")
        try:
            binary, normal_dependencies = _verify_packages(
                verifier,
                metadata["packages"],
                packages,
                expected,
                roots=(client, cargo_home),
                dependencies=extra_identities,
                optional=set(packages) - set(selection.packages),
                registry=registry_dependencies,
                binary_root=package_id,
                graph=graph,
                locked_packages=locked_packages if default_metadata is not None else None,
            )
        except _NormalGraphError:
            resolved(tree, expected, lock, metadata, mode=mode, **host_evidence)
            raise
        resolved(
            tree,
            expected,
            lock,
            metadata,
            mode=mode,
            normal_dependencies=normal_dependencies,
            **host_evidence,
        )
        files_for_mode = owned / mode if mode else owned
        if mode:
            files_for_mode.mkdir()
        locked = ["--locked", "--offline", *target_flags, *flags]
        if windows_architecture:
            # Keep admitted metadata even when no fixture binary can be selected.
            if not binary:
                raise ValueError("Select the external Rust fixture binary with default-run")
            output = _run_windows_rust_client(
                run,
                [cargo, "build", *locked],
                cwd=client,
                env=env,
                package_id=package_id,
                binary=binary,
                architecture=windows_architecture,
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
