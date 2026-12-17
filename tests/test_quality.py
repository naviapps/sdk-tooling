"""Check tool resolution still used by the Python native producers."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sdk_tooling import quality


class DevelopmentToolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def write(self, relative, value):
        (self.root / relative).write_text(value, encoding="utf-8")

    def test_wrong_tool_version_fails_before_checking_source(self):
        self.write("mise.toml", '[tools]\nruff = "0.17.3"\n')
        with (
            patch.object(quality.shutil, "which", return_value="/tools/ruff"),
            patch.object(quality.subprocess, "check_output", return_value="ruff 0.17.30"),
        ):
            with self.assertRaisesRegex(RuntimeError, "differs from mise.toml"):
                quality.tool(self.root, "ruff")

    def test_missing_tool_does_not_install_or_mutate_the_repository(self):
        self.write("mise.toml", '[tools]\nruff = "0.17.3"\n')
        with (
            patch.object(quality.shutil, "which", return_value=None),
            patch.object(quality.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "mise install"):
                quality.tool(self.root, "ruff")
            run.assert_not_called()

    def test_tool_pins_read_utf8_independently_of_the_locale(self):
        self.write("mise.toml", '# 日本語\n[tools]\nruff = "0.17.6"\n')
        result = subprocess.run(
            [
                sys.executable,
                "-E",
                "-B",
                "-X",
                "warn_default_encoding",
                "-W",
                "error::EncodingWarning",
                "-c",
                "from pathlib import Path; import sys; from sdk_tooling.quality import tool_pins; "
                "assert tool_pins(Path(sys.argv[1])) == {'ruff': '0.17.6'}",
                self.root,
            ],
            cwd=Path(quality.__file__).resolve().parents[1],
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
