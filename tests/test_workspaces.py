"""Disposable fixture workspace cleanup must preserve acceptance failures."""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sdk_tooling import workspaces
from sdk_tooling.distribution import ordinary_file


class WorkspaceTests(unittest.TestCase):
    def test_extended_windows_paths_for_drive_and_unc(self):
        for path, extended in (
            (r"C:\Temp\SDK worker", r"\\?\C:\Temp\SDK worker"),
            (r"\\host\share\SDK worker", r"\\?\UNC\host\share\SDK worker"),
            (r"\\?\C:\Temp", r"\\?\C:\Temp"),
            (r"\\?\UNC\host\share", r"\\?\UNC\host\share"),
            (r"\\.\C:\Temp", r"\\.\C:\Temp"),
        ):
            with self.subTest(path=path):
                self.assertEqual(workspaces._extended_windows_path(path), extended)

    def test_windows_workspace_canonicalizes_aliased_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve(strict=True)
            alias = parent / "alias"
            target = parent / "target"
            target.mkdir()
            try:
                alias.symlink_to(target, target_is_directory=True)
            except OSError as error:
                if getattr(error, "winerror", None) == 1314:
                    self.skipTest("Windows denied symlink creation")
                raise
            with (
                patch.object(workspaces, "os", SimpleNamespace(name="nt", path=os.path)),
                patch.object(workspaces, "_extended_windows_path", side_effect=str) as extended,
                workspaces.temporary_workspace(alias, prefix="owned-") as work,
            ):
                extended.assert_called_once_with(str(target))
                self.assertEqual(work.parent, target)
                fixture = work / "cbindgen.exe"
                fixture.touch()
                self.assertEqual(ordinary_file(work, fixture.name), fixture)
                (work / "linked.exe").symlink_to(fixture.name)
                with self.assertRaisesRegex(ValueError, "Expected an ordinary file"):
                    ordinary_file(work, "linked.exe")
            self.assertFalse(work.exists())

    @unittest.skipUnless(os.name == "nt", "requires Windows filesystem semantics")
    def test_workspace_removes_long_windows_paths(self):
        remove_tree = tempfile.TemporaryDirectory._rmtree
        with tempfile.TemporaryDirectory() as parent:
            with patch.object(tempfile.TemporaryDirectory, "_rmtree", wraps=remove_tree) as cleanup:
                with workspaces.temporary_workspace(parent, prefix="consumer-") as work:
                    self.assertEqual(work.parent, Path(parent).resolve(strict=True))
                    file = work / ("a" * 120) / ("b" * 120) / "Runtime.dll"
                    self.assertGreater(len(str(file)), 260)
                    extended = Path(workspaces._extended_windows_path(str(file)))
                    extended.parent.mkdir(parents=True)
                    extended.touch()
                    extended.chmod(stat.S_IREAD)
                self.assertEqual(
                    cleanup.call_args_list[0].args[0],
                    workspaces._extended_windows_path(str(work)),
                )
            self.assertFalse(work.exists())

    def test_workspace_removes_executable_after_late_windows_release(self):
        error = PermissionError("The native program is still locked")
        error.winerror = 5
        remove_tree = tempfile.TemporaryDirectory._rmtree

        def remove_after_release(name, *, ignore_errors):
            elapsed = sum(wait.args[0] for wait in sleep.call_args_list)
            if Path(name).name == work.name and elapsed < 20.0:
                raise error
            remove_tree(name, ignore_errors=ignore_errors)

        with (
            patch.object(tempfile.TemporaryDirectory, "_rmtree", side_effect=remove_after_release),
            patch.object(workspaces.time, "sleep") as sleep,
        ):
            with tempfile.TemporaryDirectory() as parent:
                with workspaces.temporary_workspace(parent, prefix="fixture-") as work:
                    (work / "abi.exe").touch()
                self.assertFalse(work.exists())
            self.assertFalse(Path(parent).exists())

    def test_workspace_surfaces_permanent_windows_cleanup_failure(self):
        error = PermissionError("The native program is still locked")
        error.winerror = 5
        final_error = PermissionError("The native program remains locked")
        final_error.winerror = 5
        with tempfile.TemporaryDirectory() as parent:
            with (
                patch.object(
                    tempfile.TemporaryDirectory, "_rmtree", side_effect=[error] * 8 + [final_error]
                ) as cleanup,
                patch.object(workspaces.time, "sleep") as sleep,
                self.assertRaises(PermissionError) as raised,
            ):
                with workspaces.temporary_workspace(parent, prefix="fixture-"):
                    pass
            self.assertIs(raised.exception, final_error)
            self.assertEqual(cleanup.call_count, 9)
            self.assertEqual(
                [wait.args[0] for wait in sleep.call_args_list],
                [0.1, 0.2, 0.4, 0.8, 1.6, 3.2, 6.4, 12.8],
            )

    def test_workspace_retries_windows_cleanup_errors(self):
        remove = tempfile.TemporaryDirectory.cleanup

        def cleanup(directory):
            failure = next(outcomes)
            if failure is not None:
                raise failure
            remove(directory)

        with tempfile.TemporaryDirectory() as parent:
            for winerror in (5, 32, 33, 145):
                with self.subTest(winerror=winerror):
                    error = OSError("Windows still sees a staged path")
                    error.winerror = winerror
                    outcomes = iter((error, None))
                    with (
                        patch.object(
                            tempfile.TemporaryDirectory,
                            "cleanup",
                            autospec=True,
                            side_effect=cleanup,
                        ),
                        patch.object(workspaces.time, "sleep") as sleep,
                        workspaces.temporary_workspace(parent, prefix="fixture-") as work,
                    ):
                        (work / "abi.exe").touch()
                    sleep.assert_called_once()
                    self.assertFalse(work.exists())

    def test_workspace_preserves_body_error_when_cleanup_fails(self):
        error = PermissionError("Workspace removal denied")
        body_error = ValueError("Fixture execution failed")
        body_error.add_note("Fixture diagnostic")
        with tempfile.TemporaryDirectory() as parent:
            with (
                patch.object(tempfile.TemporaryDirectory, "_rmtree", side_effect=error) as cleanup,
                patch.object(workspaces.time, "sleep") as sleep,
                self.assertRaisesRegex(ValueError, "Fixture execution failed") as raised,
            ):
                with workspaces.temporary_workspace(parent, prefix="fixture-") as work:
                    raise body_error
            cleanup.assert_called_once()
            sleep.assert_not_called()
            self.assertIs(raised.exception, body_error)
            self.assertEqual(
                raised.exception.__notes__,
                ["Fixture diagnostic", f"Could not remove temporary workspace {work}: {error}"],
            )
