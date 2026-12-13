"""--demo shows made-up data and touches nothing outside the process."""

import contextlib
import io
import json
import sqlite3
import subprocess
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from claude_watch import cli, demo


def boom(*_args, **_kwargs):
    raise AssertionError("--demo must not call this")


class DemoTests(unittest.TestCase):
    def run_demo(self, *argv):
        out = io.StringIO()
        with (
            mock.patch.object(subprocess, "run", boom),
            mock.patch.object(subprocess, "Popen", boom),
            mock.patch.object(urllib.request, "urlopen", boom),
            mock.patch.object(sqlite3, "connect", boom),
            mock.patch("builtins.open", boom),
            mock.patch.object(Path, "open", boom),
            mock.patch.object(Path, "read_text", boom),
            mock.patch.object(Path, "write_text", boom),
            mock.patch.object(Path, "iterdir", boom),
            mock.patch.object(Path, "glob", boom),
            mock.patch("shutil.which", boom),
            contextlib.redirect_stdout(out),
        ):
            code = cli.main(["--demo", *argv])
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_one_shot_shows_every_box(self):
        text = self.run_demo("--color", "never")
        for expected in (
            "Plan usage",
            "Sign-in",
            "Prompt cache",
            "me@example.com",
            "work@example.org",
            "lab@example.org",
            "api-server",
        ):
            self.assertIn(expected, text)
        self.assertIn("sign-in expired", text)
        self.assertIn("CLAUDE_CONFIG_DIR=~/.claude-lab claude auth login", text)
        self.assertIn("[running]", text)
        self.assertIn("COLD", text)

    def test_own_box_is_titled_claude_whatever_the_shell_home(self):
        # The demo is for screenshots: this shell's own CLAUDE_CONFIG_DIR must not appear in it.
        with mock.patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": "/home/me/.claude-private"}):
            text = self.run_demo("--color", "never")
        self.assertIn("Plan usage · ~/.claude ", text)
        self.assertNotIn("claude-private", text)

    def test_json(self):
        data = json.loads(self.run_demo("--json"))
        self.assertEqual([w["used_percent"] for w in data["usage"]["windows"]], [45.0, 20.0, 60.0])
        self.assertEqual(len(data["auth"]), 3)
        self.assertEqual([a["home"] for a in data["accounts"]], [str(Path.home() / ".claude-work")])
        self.assertEqual([w["label"] for w in data["accounts"][0]["windows"]], ["Session", "Week"])
        self.assertTrue(any(s["subagents"] for s in data["sessions"]))

    def test_tmux_line(self):
        self.assertIn("45%", self.run_demo("--tmux"))

    def test_usage_only(self):
        text = self.run_demo("--usage-only", "--color", "never")
        self.assertIn("pace", text)
        self.assertIn("~/.claude-work", text)

    def test_selected_row_exists(self):
        ids = cli.selectable_ids(demo.tree(demo.usage_view(demo_now()).fetched_at))
        self.assertIn(demo.SELECTED, ids)


def demo_now():
    from datetime import UTC, datetime

    return datetime.now(UTC)


if __name__ == "__main__":
    unittest.main()
