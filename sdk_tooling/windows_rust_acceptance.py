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
from .distribution import ordinary_file
from .manifest import MANIFEST, read_section, sdk_relative_path
from .windows_delivery import RID, TARGET, acceptance_source, locked_fetch_args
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

    def __init__(self, root, environment, *, disable_incremental=False):
        self.root = Path(root).resolve(strict=True)
        self._environment = environment
        self.commit, self._fingerprint = self._source_identity()
        self._support = support_inputs(self.root)
        self._output_parent = acceptance_output(self.root, environment)
        self._require_ordinary_output()
        self.host = windows.host_architecture()
        self.env, _ = windows.native_msvc_environment(
            self.host, environment, target_architecture="x64"
        )
        # Native Windows and its x64 emulation execute the x64 tests directly.
        self.env.pop("CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUNNER", None)
        self.env["RUSTUP_AUTO_INSTALL"] = "0"
        if disable_incremental:
            self.env["CARGO_INCREMENTAL"] = "0"

    def run(self, *command, cwd=None):
        subprocess.run(command, cwd=self.root if cwd is None else cwd, env=self.env, check=True)

    def fetch(self, *cargo_selection, cwd=None):
        """Fetch the locked x64 graph before offline checks."""
        self.run(*locked_fetch_args(notice_targets=()), *cargo_selection, cwd=cwd)

    def check(self, *cargo_selection, cwd=None):
        """Lint and test the SDK's selected Rust packages on Windows x64."""
        arguments = (*cargo_selection, "--target", TARGET, "--locked", "--offline")
        self.run("cargo", "clippy", *arguments, "--all-targets", "--", "-D", "warnings", cwd=cwd)
        self.run("cargo", "test", *arguments, cwd=cwd)

    def build(self, *cargo_selection, target_dir, cwd=None):
        """Build the SDK-selected fixtures offline into the supplied target directory."""
        arguments = ("--target", TARGET, "--target-dir", target_dir, "--locked", "--offline")
        self.run("cargo", "build", *cargo_selection, *arguments, cwd=cwd)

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
            self.root, match_actions=True, environment=self._environment, require_fingerprint=False
        )

    def _require_ordinary_output(self):
        if self._output_parent.is_symlink() or self._output_parent.is_junction():
            raise ValueError("Windows acceptance output requires its own directory")


def _config(root):
    settings = read_section(root, "checks").get("windows_rust")
    required = {"name", "check", "build", "controller", "target"}
    optional = {"disable_incremental", "desktop_report", "input_packages", "acceptance"}
    if (
        not isinstance(settings, dict)
        or required - settings.keys()
        or settings.keys() - (required | optional)
    ):
        raise ValueError("Declare Windows Rust acceptance under [checks.windows_rust]")
    name = settings["name"]
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", name):
        raise ValueError("Windows Rust acceptance name must be lowercase and hyphenated")
    for key in ("check", "build", "input_packages", "acceptance"):
        if key in settings and (
            not isinstance(settings[key], list)
            or not settings[key]
            or not all(
                isinstance(value, str) and value.strip() and value.isprintable()
                for value in settings[key]
            )
        ):
            raise ValueError(f"Windows Rust acceptance {key} must be a nonempty array of strings")
    for key in ("desktop_report", "disable_incremental"):
        if key in settings and not isinstance(settings[key], bool):
            raise ValueError(f"Windows Rust acceptance {key} must be a boolean")
    for key in ("controller", "target"):
        value = settings[key]
        if (
            not isinstance(value, str)
            or artifacts.canonical_relative(value) is None
            or Path(value).suffix != ".exe"
        ):
            raise ValueError(f"Windows Rust acceptance {key} must be a relative .exe path")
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
    acceptance.run(controller, target, evidence)
    data = ordinary_file(evidence, "result.json").read_bytes()
    result = json.loads(data)
    if not isinstance(result, dict) or result.get("status") != "passed":
        raise ValueError("Owned window acceptance did not pass")
    return {"sha256": hashlib.sha256(data).hexdigest(), "result": result}


def accept_manifest(root, environment, *, desktop=False):
    """Run the Rust checks and the declared owned fixture and publish verified evidence."""
    root = Path(root).resolve(strict=True)
    manifest = ordinary_file(root, MANIFEST)
    manifest_sha256 = artifacts.file_sha256(manifest)
    settings = _config(root)
    name = settings["name"]
    with_report = settings.get("desktop_report", False)
    if desktop and not with_report:
        raise ValueError("--desktop requires a declared Windows Rust desktop report")
    packages = settings.get("input_packages", ())
    inputs = _rust_inputs(root, packages) if packages else None
    acceptance = RustAcceptance(
        root, environment, disable_incremental=settings.get("disable_incremental", False)
    )

    def verify_sources():
        message = "Windows Rust sources or tools changed during acceptance"
        acceptance.verify_source(message)
        if artifacts.file_sha256(manifest) != manifest_sha256 or (
            packages and _rust_inputs(root, packages) != inputs
        ):
            raise ValueError(message)

    fields = {}
    if packages:
        fields["rustInputs"] = inputs
    if "acceptance" in settings:
        fields["acceptance"] = settings["acceptance"]
    if with_report:
        fields["desktopFixture"] = None
    output = None

    acceptance.fetch()
    acceptance.check(*settings["check"])
    with temporary_workspace(None, prefix="sdk-x64-") as build:
        build = build.resolve()
        acceptance.build(*settings["build"], target_dir=build)
        controller, target = (
            fixture_executable(build / TARGET, settings[key]) for key in ("controller", "target")
        )
        inventory = FixtureInventory(controller.parent, (controller, target))
        if not with_report or desktop:
            verify_sources()
            if with_report:
                output = acceptance.output(f"{name}-")
                fields["desktopFixture"] = _desktop_report(
                    acceptance, controller, target, output / "desktop"
                )
            else:
                acceptance.run(controller, target)
        inventory.verify_unchanged("Windows Rust fixture executables changed during acceptance")

    verify_sources()
    output = output or acceptance.output(f"{name}-")
    receipt = output / f"{name}.json"
    acceptance.write_receipt(receipt, {"desktopExecutables": inventory.hashes, **fields})
    print(f"Windows x64 Rust acceptance passed for {name} on {acceptance.host}.")
    print(f"Accepted Windows evidence: {receipt}")
    return receipt


def accept_command(args, *, root):
    if sys.platform != "win32":
        raise SystemExit("Use an owned Windows worker for runtime acceptance")
    try:
        accept_manifest(root, os.environ, desktop=args.desktop)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None
