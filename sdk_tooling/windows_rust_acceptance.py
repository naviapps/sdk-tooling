"""Shared host execution and provenance for Rust-only Windows SDK acceptance."""

import json
import os
import platform
import shutil
import subprocess
import sys
from contextlib import contextmanager, suppress
from pathlib import Path
from subprocess import run as run_inspector
from tempfile import mkdtemp

from . import artifacts, cargo_tools, vm_environment, windows
from .adapters import support_inputs, tooling_command
from .cargo import _notice_environment, locked_git_checkouts
from .cargo_build import rustflags
from .distribution import ordinary_file
from .git_context import detached_checkout, verify_checkout_revision
from .manifest import MANIFEST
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

    def __init__(self, directory, executables, *, staged_hashes=None):
        self._directory = directory
        self._executables = tuple(executables)
        self.hashes = (
            artifacts.hashes(self._executables, self._directory)
            if staged_hashes is None
            else staged_hashes
        )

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

    def run(self, *command, cwd=None, env=None, timeout=None):
        options = {} if timeout is None else {"timeout": timeout}
        subprocess.run(
            command,
            cwd=self.root if cwd is None else cwd,
            env=self.env if env is None else env,
            check=True,
            **options,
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


class _NativeAcceptance:
    """Use one locked registry executable for the complete acceptance session."""

    def __init__(self, root, environment, workspace):
        self._root = root
        self._env = _notice_environment(environment, offline=False)
        binary = cargo_tools.build_executable(
            cargo_tools.source_root(),
            "cargo-registry",
            "sdk-cargo-registry",
            env=self._env,
            target_dir=root / "target" / "sdk-tooling",
        )
        self._executable = workspace / "tools" / binary.name
        artifacts.stage_file(binary, self._executable)
        shutil.copymode(binary, self._executable)

    def invoke(self, operation, *, root, env, input_bytes):
        result = run_inspector(
            [self._executable, operation],
            cwd=root,
            env=env,
            input=input_bytes,
            capture_output=True,
        )
        if result.returncode:
            message = result.stderr.decode("utf-8", errors="replace").strip()
            prefix = "Registry notices: "
            if not message.startswith(prefix):
                raise RuntimeError("Windows Rust source or artifact inspection failed")
            raise ValueError(message.removeprefix(prefix))
        return result.stdout

    @contextmanager
    def session(self):
        with subprocess.Popen(
            [self._executable, "windows-rust"],
            cwd=self._root,
            env=self._env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as process:
            self._process = process
            try:
                yield
            except BaseException:
                if process.poll() is None:
                    process.kill()
                with suppress(BrokenPipeError):
                    process.stdin.close()
                raise
            process.stdin.close()
            if process.wait():
                raise RuntimeError("Windows Rust source or artifact inspection failed")

    def request(self, operation, **request):
        self._process.stdin.write(
            (json.dumps({"operation": operation, **request}, default=str) + "\n").encode()
        )
        self._process.stdin.flush()
        if not (line := self._process.stdout.readline()):
            raise RuntimeError("Windows Rust source or artifact inspection failed")
        response = json.loads(line)
        if "error" in response:
            raise ValueError(response["error"])
        return response["result"]


def _run_scheduled(acceptance, command):
    argv = tuple(Path(arg["path"]) if isinstance(arg, dict) else arg for arg in command["argv"])
    env = None
    if (output := command["artifacts_dir"]) is not None:
        env = acceptance.env.copy()
        vm_environment.set_value(env, vm_environment.Variable.ARTIFACTS_DIR, output)
    acceptance.run(*argv, cwd=Path(command["cwd"]), env=env, timeout=command["timeout"])


def accept_manifest(
    root, environment, *, desktop=False, packaged_desktop=False, workspace_only=False
):
    """Run the Rust checks and the declared owned fixture and publish verified evidence."""
    root = Path(root).resolve(strict=True)
    options = {
        "desktop": desktop,
        "packaged_desktop": packaged_desktop,
        "workspace_only": workspace_only,
        "hosted": environment.get("GITHUB_ACTIONS") == "true",
        "disposable_runner": environment.get("RUNNER_ENVIRONMENT") == "github-hosted",
        "captured_commit": vm_environment.value(vm_environment.Variable.SOURCE_COMMIT, environment),
        "captured_fingerprint": vm_environment.value(
            vm_environment.Variable.SOURCE_FINGERPRINT, environment
        ),
    }
    with temporary_workspace(None, prefix="sdk-x64-") as workspace:
        workspace = workspace.resolve()
        native = _NativeAcceptance(root, environment, workspace)
        with native.session():
            plan = native.request("plan", root=root, workspace=workspace, options=options)
            receipt, acceptance, fields = _accept_plan(root, environment, workspace, native, plan)
        acceptance.write_receipt(receipt, fields)
    print(f"Windows x64 Rust acceptance passed for {plan['name']} on {acceptance.host}.")
    print(f"Accepted Windows evidence: {receipt}")
    return receipt


def _accept_plan(root, environment, workspace, native, plan):
    source_changed = "Windows Rust sources or tools changed during acceptance"
    detached = plan["detached_source"]
    acceptance = RustAcceptance(
        root,
        environment,
        disable_incremental=plan["disable_incremental"],
        isolated_checkout=detached,
    )
    if acceptance._support.get(MANIFEST) != plan["manifest_sha256"]:
        raise ValueError(source_changed)

    def verify_original():
        acceptance.verify_source(source_changed)
        if detached:
            verify_checkout_revision(root, acceptance.commit)

    source = root
    if detached:
        source = workspace / "source"
        detached_checkout(root, acceptance.commit, source)

    def verify_checkouts():
        verify_original()
        if detached:
            verify_checkout_revision(source, acceptance.commit)

    fields = {}
    pins = native.request("capture-source", root=source)
    acceptance.fetch(cwd=source)
    if pins:
        locked_git_checkouts(
            source, pins, target=TARGET, environment=acceptance.env, inspect=native.invoke
        )
        fields["gitSources"] = {package: pin["rev"] for package, pin in pins.items()}
    acceptance.check(*plan["check"], cwd=source)
    consumer_files = None
    consumer_directory = workspace / "rust-consumer"
    if plan["run_consumer"]:
        verify_original()
        evidence = consumer_directory / "rust-consumer.json"
        acceptance.run(
            *tooling_command(
                "rust-c-consumers",
                "--language",
                "rust",
                "--windows-architecture",
                "x64",
                "--revision",
                acceptance.commit,
                "--evidence",
                evidence,
                root=root,
            )
        )
        ordinary_file(consumer_directory, evidence.name)
        consumer_files = artifacts.hashes(artifacts.files(consumer_directory), consumer_directory)
    if plan["rust_consumer"]:
        fields["rustConsumer"] = consumer_files
    name = plan["name"]
    output = None
    if (build := plan["build"]) is not None:
        build_env = None
        if build["static_crt"]:
            flags = [*rustflags(acceptance.env), "-Ctarget-feature=+crt-static"]
            build_env = acceptance.env | {"CARGO_ENCODED_RUSTFLAGS": "\x1f".join(flags)}
        acceptance.build(
            *build["selection"],
            target_dir=Path(build["target_dir"]),
            cwd=source,
            env=build_env,
        )
        if (fixtures := native.request("capture-fixtures")) is not None:
            verify_checkouts()
            if fixtures["needs_output"]:
                output = acceptance.output(f"{name}-")
            while (command := native.request("next-fixture", output=output)) is not None:
                _run_scheduled(acceptance, command)
    verify_checkouts()
    fields.update(native.request("finish"))
    output = output or acceptance.output(f"{name}-")
    for relative, digest in (consumer_files or {}).items():
        artifacts.stage_file(
            consumer_directory / relative, output / relative, expected_sha256=digest
        )
    return output / f"{name}.json", acceptance, fields


def accept_command(args, *, root):
    if sys.platform != "win32":
        raise SystemExit("Use an owned Windows worker for runtime acceptance")
    try:
        accept_manifest(
            root,
            os.environ,
            desktop=args.desktop,
            packaged_desktop=args.packaged_desktop,
            workspace_only=args.workspace_only,
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
