import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sdk_tooling.cargo_build import (
    CargoBuildReceipt,
    compile_darwin_slices,
    compile_units,
    verify_units,
)
from sdk_tooling.cargo_tools import build_executable
from sdk_tooling.ffi import cargo_build_receipt
from tests.cargo_build_fixtures import FIXTURE_PACKAGE, FIXTURE_UNIT, fixture_dependencies

TARGET = "x86_64-pc-windows-msvc"


def cargo_output(artifacts, *, complete=True):
    messages = list(artifacts)
    if complete:
        messages.append({"reason": "build-finished", "success": True})
    return "\n".join(map(json.dumps, messages)).encode("utf-8")


def cargo_process(**options):
    return patch(
        "sdk_tooling.cargo_build.subprocess",
        SimpleNamespace(
            run=Mock(**options),
            PIPE=subprocess.PIPE,
            CalledProcessError=subprocess.CalledProcessError,
        ),
    )


class CargoHelperBuildTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cargo = self.root / "pinned tools" / "cargo"
        self.target_dir = self.root / "build products"
        self.env = dict(PATH=str(self.cargo.parent))
        self.enterContext(
            patch("sdk_tooling.cargo_tools.shutil.which", return_value=str(self.cargo))
        )

    def build(self):
        return build_executable(
            self.root,
            "tool-crate",
            "helper",
            env=self.env,
            target=TARGET,
            target_dir=self.target_dir,
        )

    def test_helper_build_keeps_one_absolute_existing_executable(self):
        executable = self.root / "helper.exe"
        executable.touch()
        artifact = {
            "reason": "compiler-artifact",
            "target": {"name": "helper"},
            "executable": str(executable),
        }
        other = artifact | {"target": {"name": "other"}}
        no_executable = artifact | {"executable": None}
        output = cargo_output([other, no_executable, artifact])
        with cargo_process(return_value=SimpleNamespace(stdout=output)) as cargo:
            self.assertEqual(self.build(), executable)
        command = cargo.run.call_args.args[0]
        self.assertEqual(
            command[:8],
            [
                self.cargo,
                "build",
                "--quiet",
                "--locked",
                "--target",
                TARGET,
                "--target-dir",
                self.target_dir,
            ],
        )
        self.assertEqual(command[-3:], ["--bin", "helper", "--message-format=json"])

        for artifacts in (
            [other, no_executable],
            [artifact, artifact],
            [artifact | {"executable": executable.name}],
            [artifact | {"executable": str(self.root / "missing.exe")}],
        ):
            with (
                self.subTest(artifacts=artifacts),
                cargo_process(return_value=SimpleNamespace(stdout=cargo_output(artifacts))),
                self.assertRaisesRegex(ValueError, "one SDK Tooling executable for helper"),
            ):
                self.build()

    def test_helper_build_failure_keeps_compiler_and_cargo_diagnostics(self):
        source = self.root / "source with spaces" / "main.rs"
        rendered = f"error: invalid helper source\n --> {source}:4:3\n"
        message = json.dumps({"reason": "compiler-message", "message": {"rendered": rendered}})
        plain = "error: could not compile helper"
        cargo_script = (
            f"import sys\nprint({message!r})\nprint({plain!r}, file=sys.stderr)\nsys.exit(101)\n"
        )
        run = subprocess.run
        compiler_stderr = StringIO()
        with tempfile.TemporaryFile() as cargo_stderr:

            def run_fixture(command, **options):
                if not options.get("capture_output") and options.get("stderr") is None:
                    options["stderr"] = cargo_stderr
                options["env"] = None
                return run([sys.executable, "-B", "-c", cargo_script, *command], **options)

            with (
                patch.object(subprocess, "run", side_effect=run_fixture),
                redirect_stderr(compiler_stderr),
                self.assertRaises(subprocess.CalledProcessError) as error,
            ):
                self.build()
            cargo_stderr.seek(0)
            self.assertEqual(cargo_stderr.read().decode().splitlines(), [plain])
        self.assertEqual(compiler_stderr.getvalue(), rendered)
        self.assertEqual(error.exception.returncode, 101)
        self.assertIn(self.target_dir, error.exception.cmd)


class CargoBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.receipt_tool = cls.enterClassContext(cargo_build_receipt(cwd=directory))

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target_dir = self.root / "target"
        self.library = self.target_dir / TARGET / "release/fixture.dll"
        self.library.parent.mkdir(parents=True)
        self.library.touch()
        self.env = {"CARGO_TARGET_DIR": str(self.target_dir)}
        self.identity = self.root.as_uri() + "#fixture-ffi@0.1.0"
        self.manifest = str(self.root / "Cargo.toml")
        self.graph = SimpleNamespace(
            root=self.root,
            roots=["fixture-ffi"],
            packages=[
                {
                    **FIXTURE_PACKAGE,
                    "source": None,
                    "id": self.identity,
                    "manifest_path": self.manifest,
                }
            ],
        )

    def artifact(self, path, *, features=(), kind="cdylib", **values):
        if path.is_absolute():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        return {
            "reason": "compiler-artifact",
            "package_id": self.identity,
            "manifest_path": self.manifest,
            "target": {"name": "fixture", "kind": [kind], "crate_types": [kind]},
            "filenames": [str(path)],
            "features": list(features),
        } | values

    def compile(self, artifacts, *, complete=True):
        output = cargo_output(artifacts, complete=complete)
        with cargo_process(return_value=SimpleNamespace(stdout=output)) as cargo:
            units = compile_units(
                graph=self.graph,
                target=TARGET,
                library=self.library,
                env=self.env,
                rustc_args=("-Clink-arg=/Brepro",),
                receipt_tool=self.receipt_tool,
            )
        cargo.run.assert_called_once_with(
            [
                "cargo",
                "rustc",
                "--lib",
                "-p",
                "fixture-ffi",
                "--release",
                "--target",
                TARGET,
                "--locked",
                "--offline",
                "--message-format=json-render-diagnostics",
                "--",
                "-Clink-arg=/Brepro",
            ],
            cwd=self.root,
            env=self.env,
            stdout=subprocess.PIPE,
            check=True,
        )
        return units

    def test_reuses_only_the_identical_request_with_the_verified_helper(self):
        evidence = {TARGET: [FIXTURE_UNIT]}
        dependencies = fixture_dependencies(TARGET)
        with (
            cargo_build_receipt(cwd=self.root) as verifier,
            patch("sdk_tooling.rust_tools.subprocess.run", wraps=subprocess.run) as run,
        ):
            for _ in range(2):
                verifier.verify(evidence, dependencies, [TARGET], "fixture-ffi", "fixture")
            requests = [call for call in run.call_args_list if call.args[0][1:] == ["verify"]]
            self.assertEqual(len(requests), 1)

            with self.assertRaisesRegex(ValueError, "outside its dependency graph"):
                changed = {TARGET: [FIXTURE_UNIT | {"features": ["unlocked"]}]}
                verifier.verify(changed, dependencies, [TARGET], "fixture-ffi", "fixture")
            self.assertNotEqual(run.call_args.kwargs["input"], requests[0].kwargs["input"])

            executable = requests[0].args[0][0]
            executable.write_bytes(b"changed verifier")
            with self.assertRaisesRegex(ValueError, "compiled .* changed during inspection"):
                verifier.verify(evidence, dependencies, [TARGET], "fixture-ffi", "fixture")
            self.assertEqual(run.call_count, 3)

    def test_records_same_package_feature_sets_on_host_and_target(self):
        host = self.target_dir / "release/deps/fixture.rlib"
        target = self.target_dir / TARGET / "release/deps/fixture.rlib"
        artifacts = [
            self.artifact(host, features=["build"], kind="lib", fresh=False),
            self.artifact(target, features=["runtime"], kind="lib", fresh=True),
            self.artifact(self.library),
        ]
        units = self.compile(artifacts)
        self.assertEqual(units, self.compile(reversed(artifacts)))
        self.assertEqual(
            [(unit["compilation"], unit["kind"], unit["features"]) for unit in units],
            [
                ("target", ["cdylib"], []),
                ("host", ["lib"], ["build"]),
                ("target", ["lib"], ["runtime"]),
            ],
        )
        self.assertNotIn(str(self.root), json.dumps(units))
        dependencies = fixture_dependencies(TARGET)
        dependencies["packages"][0]["features"][TARGET] = ["build", "runtime", "workspace-only"]
        verify_units(
            {TARGET: units},
            dependencies,
            [TARGET],
            "fixture-ffi",
            "fixture",
            receipt_tool=self.receipt_tool,
        )

    def test_requires_exact_package_and_named_output_from_successful_build(self):
        cases = [
            (self.artifact(self.library, package_id="wrong"), "verified dependency"),
            (self.artifact(self.library, manifest_path="wrong"), "verified dependency"),
            (self.artifact(self.root / self.library.name), "compilation directory"),
            (self.artifact(Path("fixture.dll")), "absolute paths"),
            (self.artifact(self.library.with_name("different.dll")), "selected native library"),
        ]
        for artifact, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.compile([artifact])
        with self.assertRaisesRegex(ValueError, "successful native build"):
            self.compile([self.artifact(self.library)], complete=False)

    def test_rust_record_preserves_json_strings(self):
        source = 'git+https://example.com/日本/"dependency"?branch=one\\two\tpath'
        dependency = self.target_dir / TARGET / "release/deps/fixture.rlib"
        self.graph.packages.append(
            {
                "id": "dependency",
                "manifest_path": self.manifest,
                "name": "dependency",
                "version": "1.0.0",
                "source": source,
            }
        )
        external, selected = self.compile(
            [
                self.artifact(self.library),
                self.artifact(dependency, package_id="dependency", kind="lib"),
            ]
        )
        self.assertEqual(external["source"], source)
        self.assertEqual(selected, FIXTURE_UNIT)
        self.assertEqual(
            tuple(selected), (*FIXTURE_PACKAGE, "targetName", "compilation", "kind", "features")
        )

    def test_darwin_slices_use_target_order_and_the_supplied_cargo_environment(self):
        targets = ("x86_64-apple-darwin", "aarch64-apple-darwin")
        paths = [self.target_dir / target / "release/libfixture.dylib" for target in targets]
        install_name = "@rpath/CFixture.framework/Versions/A/CFixture"
        deployment = "-Clink-arg=-mmacosx-version-min=26.0"
        remap = "--remap-path-prefix=/local checkout=/workspace"
        env = {"MACOSX_DEPLOYMENT_TARGET": "25.0", "RUSTFLAGS": "-v -Cdebuginfo=2"}

        def compile_slices(environment):
            outputs = [
                SimpleNamespace(stdout=cargo_output([self.artifact(path)])) for path in paths
            ]
            record = Mock(
                return_value=SimpleNamespace(
                    returncode=0, stderr=b"", stdout=json.dumps([FIXTURE_UNIT]).encode()
                )
            )
            with cargo_process(side_effect=outputs) as cargo:
                libraries, units = compile_darwin_slices(
                    root=self.root,
                    package="fixture-ffi",
                    packages_by_target={target: iter(self.graph.packages) for target in targets},
                    library="fixture",
                    install_name=install_name,
                    minimum_macos="26.0",
                    target_directory=self.target_dir,
                    env=environment,
                    receipt_tool=CargoBuildReceipt(record),
                )
            self.assertEqual(libraries, paths)
            self.assertEqual(list(units), list(targets))
            self.assertEqual(list(units.values()), [[FIXTURE_UNIT], [FIXTURE_UNIT]])
            self.assertEqual([call.args[0] for call in record.call_args_list], ["record", "record"])
            calls = cargo.run.call_args_list
            commands = [call.args[0] for call in calls]
            self.assertEqual(
                [command[command.index("--target") + 1] for command in commands], list(targets)
            )
            for call in calls:
                self.assertEqual(call.kwargs["cwd"], self.root)
                self.assertEqual(call.kwargs["env"]["MACOSX_DEPLOYMENT_TARGET"], "26.0")
                self.assertEqual(call.kwargs["env"]["CARGO_TARGET_DIR"], str(self.target_dir))
                self.assertEqual(call.kwargs["env"]["CARGO_PROFILE_RELEASE_STRIP"], "none")
                self.assertEqual(call.kwargs["env"]["ZERO_AR_DATE"], "1")
                self.assertEqual(
                    call.args[0][-5:],
                    [
                        f"-Clink-arg=-Wl,-install_name,{install_name}",
                        "-Clink-arg=-Xlinker",
                        "-Clink-arg=-oso_prefix",
                        "-Clink-arg=-Xlinker",
                        f"-Clink-arg={self.target_dir}/",
                    ],
                )
            return calls[0].kwargs["env"]["CARGO_ENCODED_RUSTFLAGS"].split("\x1f")

        self.assertEqual(compile_slices(env), ["-v", "-Cdebuginfo=2", deployment])
        self.assertEqual(env["MACOSX_DEPLOYMENT_TARGET"], "25.0")
        self.assertEqual(compile_slices(env | {"CARGO_ENCODED_RUSTFLAGS": ""}), [deployment])
        self.assertEqual(
            compile_slices(env | {"CARGO_ENCODED_RUSTFLAGS": f"{deployment}\x1f{remap}"}),
            [remap, deployment],
        )

    def test_cargo_failure_keeps_rendered_diagnostics_and_the_original_exit(self):
        messages = [
            {"reason": "compiler-message", "message": None},
            {"reason": "compiler-message", "message": {"rendered": "error: invalid source\n"}},
        ]
        output = b"not cargo JSON\n" + "\n".join(map(json.dumps, messages)).encode()
        failure = subprocess.CalledProcessError(101, ["cargo"], output=output)
        stderr = StringIO()
        with (
            cargo_process(side_effect=failure),
            redirect_stderr(stderr),
            self.assertRaises(subprocess.CalledProcessError) as raised,
        ):
            compile_units(
                graph=self.graph,
                target=TARGET,
                library=self.library,
                env=self.env,
                rustc_args=(),
                receipt_tool=self.receipt_tool,
            )
        self.assertIs(raised.exception, failure)
        self.assertEqual(stderr.getvalue(), "error: invalid source\n")

    def test_receipt_rejects_missing_unresolved_or_inconsistent_units(self):
        cases = [
            ({}, "selected targets"),
            ({TARGET: []}, "no compiled units"),
            ({TARGET: [dict(FIXTURE_UNIT, name="unknown")]}, "dependency graph"),
            ({TARGET: [dict(FIXTURE_UNIT, features=["unknown"])]}, "dependency graph"),
            (
                {TARGET: [dict(FIXTURE_UNIT, targetName="/private/artifact")]},
                "invalid compiler artifact",
            ),
            ({TARGET: [dict(FIXTURE_UNIT, compilation="host")]}, "ordered native build"),
            ({TARGET: [FIXTURE_UNIT, FIXTURE_UNIT]}, "ordered native build"),
        ]
        for receipt, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                verify_units(
                    receipt,
                    fixture_dependencies(TARGET),
                    [TARGET],
                    "fixture-ffi",
                    "fixture",
                    receipt_tool=self.receipt_tool,
                )
