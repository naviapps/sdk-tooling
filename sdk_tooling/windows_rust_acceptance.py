"""Shared host execution and provenance for Rust-only Windows SDK acceptance."""

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
from pathlib import Path
from tempfile import mkdtemp

from . import artifacts, vm_environment, windows
from .adapters import support_inputs
from .cargo import locked_git_checkouts, workspace_git_pins
from .cargo_build import rustflags
from .distribution import ordinary_file
from .git_context import detached_checkout, verify_checkout_revision
from .manifest import MANIFEST, parse_section, sdk_relative_path
from .windows_acceptance import RID, TARGET, acceptance_source, x64_environment
from .workspaces import temporary_workspace


def acceptance_output(root, environment):
    """Select the parent directory for the SDK's Windows acceptance evidence."""
    if (runner_temp := environment.get("RUNNER_TEMP")) is not None:
        temporary = Path(runner_temp)
        if not temporary.is_absolute() or not temporary.is_dir():
            raise ValueError("Set RUNNER_TEMP to an absolute runner temporary directory")
        return temporary / "sdk-acceptance"
    return vm_environment.artifacts_dir(environment) or Path(root) / ".native-build"


def fixture_executable(directory, name):
    """Return an ordinary x64 PE fixture executable from the build output."""
    executable = ordinary_file(directory, name)
    windows.require_pe_machine(executable, "x64")
    return executable


class FixtureInventory:
    """Capture the fixture bytes used for the receipt and verify them after execution."""

    def __init__(self, directory, executables):
        self._directory = directory
        self._executables = tuple(executables)
        self.hashes = artifacts.hashes(self._executables, self._directory)

    def verify_unchanged(self, error_message):
        if artifacts.hashes(self._executables, self._directory) != self.hashes:
            raise ValueError(error_message)


class RustAcceptance:
    """Check one pinned source and run its SDK-owned fixtures on Windows x64."""

    def __init__(self, root, environment, *, disable_incremental=False, isolated_checkout=False):
        self.root = Path(root).resolve(strict=True)
        self._environment = environment
        self._isolated_checkout = isolated_checkout
        self.commit, self._fingerprint = self._source_identity()
        self._support = support_inputs(self.root)
        self._output_parent = acceptance_output(self.root, environment)
        self._require_ordinary_output()
        self.host, self.env, _ = x64_environment(environment)
        if disable_incremental:
            self.env["CARGO_INCREMENTAL"] = "0"

    def run(self, *command, cwd=None, env=None):
        subprocess.run(
            command,
            cwd=self.root if cwd is None else cwd,
            env=self.env if env is None else env,
            check=True,
        )

    def fetch(self, *cargo_selection, cwd=None):
        """Fetch the locked x64 graph before offline checks."""
        self.run("cargo", "fetch", "--locked", "--target", TARGET, *cargo_selection, cwd=cwd)

    def check(self, *cargo_selection, cwd=None):
        """Lint and test the SDK's selected Rust packages on Windows x64."""
        arguments = (*cargo_selection, "--target", TARGET, "--locked", "--offline")
        self.run("cargo", "clippy", *arguments, "--all-targets", "--", "-D", "warnings", cwd=cwd)
        self.run("cargo", "test", *arguments, cwd=cwd)

    def build(self, *cargo_selection, target_dir, cwd=None, env=None):
        """Build the SDK-selected fixtures offline into the supplied target directory."""
        arguments = ("--target", TARGET, "--target-dir", target_dir, "--locked", "--offline")
        self.run("cargo", "build", *cargo_selection, *arguments, cwd=cwd, env=env)

    def output(self, prefix):
        """Create a private evidence directory under the selected output parent."""
        self._require_ordinary_output()
        self._output_parent.mkdir(parents=True, exist_ok=True)
        return Path(mkdtemp(dir=self._output_parent, prefix=prefix)).resolve()

    def verify_source(self, error_message):
        """Check that the original source identity and supporting files have not changed."""
        if (
            self._source_identity() != (self.commit, self._fingerprint)
            or support_inputs(self.root) != self._support
        ):
            raise ValueError(error_message)

    def write_receipt(self, path, fields):
        """Write the standard provenance and the SDK's verified fixture evidence."""
        receipt = {
            "source": self.commit,
            "workspaceFingerprint": self._fingerprint,
            "target": TARGET,
            "runtime": RID,
            "hostArchitecture": self.host,
            "supportInputs": self._support,
            "os": platform.platform(),
            "run": self.env.get("GITHUB_RUN_ID"),
            "attempt": self.env.get("GITHUB_RUN_ATTEMPT"),
        }
        if receipt.keys() & fields.keys():
            raise ValueError("SDK fixture must supply only distinct extra receipt fields")
        artifacts.write_json(path, receipt | fields)

    def _source_identity(self):
        return acceptance_source(
            self.root,
            match_actions=True,
            environment=self._environment,
            require_fingerprint=False,
            isolated_checkout=self._isolated_checkout,
        )

    def _require_ordinary_output(self):
        if self._output_parent.is_symlink() or self._output_parent.is_junction():
            raise ValueError("Windows acceptance output requires its own directory")


def _config(root, manifest):
    settings = parse_section(manifest, "checks").get("windows_rust")
    required = {"name", "check", "build"}
    optional = {
        "controller",
        "target",
        "executable",
        "static_crt",
        "packaged_desktop",
        "disable_incremental",
        "desktop_report",
        "input_packages",
        "acceptance",
        "detached_source",
        "git_dependencies",
        "allow_hosted_desktop",
    }
    if (
        not isinstance(settings, dict)
        or required - settings.keys()
        or settings.keys() - (required | optional)
    ):
        raise ValueError("Declare Windows Rust acceptance under [checks.windows_rust]")
    name = settings["name"]
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", name):
        raise ValueError("Windows Rust acceptance name must be lowercase and hyphenated")
    for key in ("check", "build", "input_packages", "acceptance", "git_dependencies"):
        if key in settings and (
            not isinstance(settings[key], list)
            or not settings[key]
            or not all(
                isinstance(value, str) and value.strip() and value.isprintable()
                for value in settings[key]
            )
        ):
            raise ValueError(f"Windows Rust acceptance {key} must be a nonempty array of strings")
    for key in (
        "desktop_report",
        "disable_incremental",
        "detached_source",
        "allow_hosted_desktop",
        "static_crt",
        "packaged_desktop",
    ):
        if key in settings and not isinstance(settings[key], bool):
            raise ValueError(f"Windows Rust acceptance {key} must be a boolean")
    fixtures = settings.keys() & {"executable", "controller", "target"}
    if fixtures == {"executable"}:
        if settings.get("desktop_report"):
            raise ValueError("Windows Rust desktop report requires a controller and target")
    elif fixtures == {"controller", "target"}:
        if settings.get("packaged_desktop"):
            raise ValueError("Windows Rust packaged desktop requires a single executable")
    else:
        raise ValueError("Declare one Windows Rust executable or a controller and target")
    for key in sorted(fixtures):
        value = settings[key]
        if (
            not isinstance(value, str)
            or artifacts.canonical_relative(value) is None
            or Path(value).suffix != ".exe"
        ):
            raise ValueError(f"Windows Rust acceptance {key} must be a relative .exe path")
    if "controller" in fixtures:
        controller, target = (Path(settings[key]) for key in ("controller", "target"))
        if controller == target or controller.parent != target.parent:
            raise ValueError("Windows Rust acceptance executables must share a build directory")
    for package in settings.get("input_packages", ()):
        sdk_relative_path(root, package, "Windows Rust input package")
    return settings


def _rust_inputs(root, packages):
    paths = [Path(name) for name in ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml")]
    for package in map(Path, packages):
        paths.append(package / "Cargo.toml")
        for directory in ("src", "tests"):
            paths.extend(
                path.relative_to(root) for path in (root / package / directory).rglob("*.rs")
            )
    return artifacts.hashes((ordinary_file(root, path) for path in paths), root)


def _desktop_report(acceptance, controller, target, evidence):
    env = acceptance.env.copy()
    vm_environment.set_value(env, vm_environment.Variable.ARTIFACTS_DIR, evidence.parent)
    acceptance.run(controller, target, evidence, cwd=controller.parent, env=env)
    data = ordinary_file(evidence, "result.json").read_bytes()
    result = json.loads(data)
    if not isinstance(result, dict) or result.get("status") != "passed":
        raise ValueError("Owned window acceptance did not pass")
    return {"sha256": hashlib.sha256(data).hexdigest(), "result": result}


def accept_manifest(root, environment, *, desktop=False, packaged_desktop=False):
    """Run the Rust checks and the declared owned fixture and publish verified evidence."""
    root = Path(root).resolve(strict=True)
    manifest = ordinary_file(root, MANIFEST).read_bytes()
    manifest_text = _manifest_text(manifest)
    settings = _config(root, manifest_text)
    name = settings["name"]
    with_report = settings.get("desktop_report", False)
    with_msix = settings.get("packaged_desktop", False)
    single_fixture = "executable" in settings
    if desktop and not with_report:
        raise ValueError("--desktop requires a declared Windows Rust desktop report")
    if packaged_desktop and not with_msix:
        raise ValueError("--packaged-desktop requires a declared Windows Rust MSIX fixture")
    if packaged_desktop and (
        environment.get("GITHUB_ACTIONS") != "true"
        or environment.get("RUNNER_ENVIRONMENT") != "github-hosted"
    ):
        raise ValueError("The MSIX fixture requires a disposable GitHub-hosted Windows runner")
    if (
        desktop
        and not settings.get("allow_hosted_desktop", True)
        and environment.get("GITHUB_ACTIONS") == "true"
    ):
        raise ValueError("Desktop effects require an owned interactive Windows desktop")
    detached = settings.get("detached_source", False)
    packages = settings.get("input_packages", ())
    acceptance = RustAcceptance(
        root,
        environment,
        disable_incremental=settings.get("disable_incremental", False),
        isolated_checkout=detached,
    )
    source_changed = "Windows Rust sources or tools changed during acceptance"
    if acceptance._support.get(MANIFEST) != hashlib.sha256(manifest).hexdigest():
        raise ValueError(source_changed)

    def verify_original():
        acceptance.verify_source(source_changed)
        if detached:
            verify_checkout_revision(root, acceptance.commit)

    fields = {}
    if "acceptance" in settings:
        fields["acceptance"] = settings["acceptance"]
    if with_report:
        fields["desktopFixture"] = None
    if with_msix:
        fields["packagedDesktop"] = packaged_desktop
    output = None

    with temporary_workspace(None, prefix="sdk-x64-") as workspace:
        workspace = workspace.resolve()
        source = root
        if detached:
            source = workspace / "source"
            detached_checkout(root, acceptance.commit, source)
            if _manifest_text(ordinary_file(source, MANIFEST).read_bytes()) != manifest_text:
                raise ValueError(source_changed)
        inputs = _rust_inputs(source, packages) if packages else None
        if packages:
            fields["rustInputs"] = inputs

        def verify_build_source():
            if detached:
                verify_checkout_revision(source, acceptance.commit)
            if packages and _rust_inputs(source, packages) != inputs:
                raise ValueError(source_changed)

        pins = workspace_git_pins(source, settings.get("git_dependencies", ()))
        acceptance.fetch(cwd=source)
        if pins:
            locked_git_checkouts(source, pins, target=TARGET, environment=acceptance.env)
            fields["gitSources"] = {package: pin["rev"] for package, pin in pins.items()}
        acceptance.check(*settings["check"], cwd=source)
        build = workspace / "target"
        build_env = None
        if settings.get("static_crt", False):
            flags = rustflags(acceptance.env)
            build_env = acceptance.env | {
                "CARGO_ENCODED_RUSTFLAGS": "\x1f".join([*flags, "-Ctarget-feature=+crt-static"]),
            }
        acceptance.build(*settings["build"], target_dir=build, cwd=source, env=build_env)
        fixture_keys = ("executable",) if single_fixture else ("controller", "target")
        fixtures = tuple(fixture_executable(build / TARGET, settings[key]) for key in fixture_keys)
        if detached or single_fixture:
            candidate = workspace / "consumer"
            fixtures = tuple(
                artifacts.stage_native(path, candidate / path.name) for path in fixtures
            )
        inventory = FixtureInventory(fixtures[0].parent, fixtures)
        fixture_changed = "Windows Rust fixture executables changed during acceptance"
        if not with_report or desktop:
            verify_original()
            verify_build_source()
            if with_report:
                output = acceptance.output(f"{name}-")
                fields["desktopFixture"] = _desktop_report(
                    acceptance, *fixtures, output / "desktop"
                )
            elif single_fixture:
                (executable,) = fixtures
                acceptance.run(executable, cwd=executable.parent)
                if packaged_desktop:
                    inventory.verify_unchanged(fixture_changed)
                    work = workspace / "msix"
                    work.mkdir()
                    subprocess.run(
                        (executable, "--verify-msix"),
                        cwd=work,
                        env=acceptance.env,
                        check=True,
                        timeout=180,
                    )
            else:
                acceptance.run(*fixtures)
        inventory.verify_unchanged(fixture_changed)
        verify_build_source()

    verify_original()
    output = output or acceptance.output(f"{name}-")
    receipt = output / f"{name}.json"
    executables_key = "fixtureExecutables" if single_fixture else "desktopExecutables"
    acceptance.write_receipt(receipt, {executables_key: inventory.hashes, **fields})
    print(f"Windows x64 Rust acceptance passed for {name} on {acceptance.host}.")
    print(f"Accepted Windows evidence: {receipt}")
    return receipt


def _manifest_text(data):
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def accept_command(args, *, root):
    if sys.platform != "win32":
        raise SystemExit("Use an owned Windows worker for runtime acceptance")
    try:
        accept_manifest(
            root, os.environ, desktop=args.desktop, packaged_desktop=args.packaged_desktop
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
