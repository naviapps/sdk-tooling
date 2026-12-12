import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class CommandTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sdk-command-")))
        self.env = {"PATH": str(self.root / "tools"), "SDK_NATIVE_LIBRARY": "accepted-native"}
        self.calls = []
        self.enterContext(
            patch.object(
                subprocess,
                "run",
                side_effect=AssertionError("Unit tests must inject external commands"),
            )
        )

    def run_command(self, argv, **options):
        self.calls.append((argv, options))
        self.assertTrue(options["check"])
        self.assertNotIn("shell", options)
        return subprocess.CompletedProcess(argv, 0)

    def file(self, relative, content=b"owned bytes"):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path
