import unittest
from pathlib import Path

from sdk_tooling import vm_environment as vm


class VMEnvironmentTests(unittest.TestCase):
    def test_obsolete_artifact_directory_does_not_select_a_destination(self):
        selected = Path.cwd() / "results"
        obsolete = {"NAVI_CI_ARTIFACTS": str(Path.cwd() / "foreign")}
        self.assertIsNone(vm.artifacts_dir(obsolete))
        self.assertEqual(
            vm.artifacts_dir(obsolete | {"VM_RUNNER_ARTIFACTS_DIR": str(selected)}), selected
        )

    def test_child_environment_replaces_or_removes_the_selected_variable(self):
        variable = vm.Variable.ARTIFACTS_DIR
        env = {str(variable): "old", "OTHER": "retained"}
        path = Path.cwd() / "results"
        vm.set_value(env, variable, path)
        self.assertEqual(env, {str(variable): str(path), "OTHER": "retained"})
        self.assertEqual(vm.artifacts_dir(env), path)

        vm.set_value(env, variable, None)
        self.assertEqual(env, {"OTHER": "retained"})

    def test_paths_are_absolute(self):
        for read, variable in (
            (vm.artifacts_dir, vm.Variable.ARTIFACTS_DIR),
            (vm.source_manifest, vm.Variable.SOURCE_MANIFEST),
        ):
            with self.subTest(variable=variable):
                path = Path.cwd() / "selected"
                self.assertEqual(read({str(variable): str(path)}), path)
                self.assertIsNone(read({str(variable): ""}))
                with self.assertRaisesRegex(ValueError, "absolute path"):
                    read({str(variable): "relative"})

    def test_captured_source_fields_require_their_matching_digest(self):
        archive = {"VM_RUNNER_SOURCE_COMMIT": "a" * 40}
        self.assertEqual(vm.source_identity(archive, require_fingerprint=False), ("a" * 40, None))
        with self.assertRaisesRegex(ValueError, "workspace SHA-256"):
            vm.source_identity(archive)
        path = Path.cwd() / ".navi-ci-source-files.json"
        with self.assertRaisesRegex(ValueError, "manifest path and SHA-256"):
            vm.source_files({"VM_RUNNER_SOURCE_FILES": str(path)})

        env = {
            **archive,
            "VM_RUNNER_SOURCE_FINGERPRINT": "b" * 64,
            "VM_RUNNER_SOURCE_FILES": str(path),
            "VM_RUNNER_SOURCE_FILES_SHA256": "c" * 64,
        }
        self.assertEqual(vm.source_identity(env), ("a" * 40, "b" * 64))
        self.assertEqual(vm.source_files(env), (path, "c" * 64))
