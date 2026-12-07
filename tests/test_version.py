"""The version has a single source: claude_watch.__version__."""

from __future__ import annotations

import io
import re
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import claude_watch
from claude_watch import cli

ROOT = Path(__file__).resolve().parent.parent


class VersionTests(unittest.TestCase):
    def test_pyproject_reads_version_from_init(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text())
        self.assertNotIn("version", data["project"])
        self.assertIn("version", data["project"]["dynamic"])
        path = data["tool"]["hatch"]["version"]["path"]
        self.assertEqual(path, "src/claude_watch/__init__.py")
        text = (ROOT / path).read_text()
        self.assertEqual(re.findall(r'^__version__ = "([^"]+)"$', text, re.M), [claude_watch.__version__])

    def test_version_is_semver(self):
        self.assertRegex(claude_watch.__version__, r"^\d+\.\d+\.\d+$")

    def test_cli_version_output(self):
        out = io.StringIO()
        with mock.patch("sys.argv", ["claude-watch", "--version"]), redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main()
        self.assertEqual(out.getvalue().strip(), f"claude-watch {claude_watch.__version__}")


if __name__ == "__main__":
    unittest.main()
