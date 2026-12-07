"""Sign-in block, title and terminal title for claude-watch. Offline: the CLI is faked."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from claude_watch import auth as ca
from claude_watch import cli as cw

NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
HOME = Path.home() / ".claude"
OTHER = Path("/tmp/elsewhere/.claude-work")


def login(days: float | None, home: Path = HOME, **kw) -> ca.Login:
    expires = NOW + timedelta(days=days) if days is not None else None
    return ca.Login(home, True, email="me@example.com", plan="Max 5x", expires_at=expires, **kw)


def fake_runner(payload: dict, seen: list):
    def run(cmd, **kw):
        seen.append(kw["env"])
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    return run


class ReadLoginTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(ca.shutil, "which", return_value="/usr/bin/claude")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_parses_status(self):
        seen: list = []
        payload = {
            "loggedIn": True,
            "email": "me@example.com",
            "planTier": "max_5x",
            "loginExpiresAt": "2027-01-05T06:15:07.632Z",
        }
        got = ca.read_login(OTHER, fake_runner(payload, seen))
        self.assertTrue(got.logged_in)
        self.assertEqual(got.plan, "Max 5x")
        self.assertEqual(got.expires_at, datetime(2027, 1, 5, 6, 15, 7, 632000, tzinfo=UTC))
        self.assertEqual(seen[0]["CLAUDE_CONFIG_DIR"], str(OTHER))

    def test_default_home_runs_with_config_dir_unset(self):
        seen: list = []
        with mock.patch.dict(ca.os.environ, {"CLAUDE_CONFIG_DIR": "/somewhere"}):
            ca.read_login(ca.DEFAULT_CONFIG, fake_runner({"loggedIn": False}, seen))
        self.assertNotIn("CLAUDE_CONFIG_DIR", seen[0])

    def test_bad_output_is_an_error_not_a_crash(self):
        def run(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 1, stdout="oops", stderr="")

        got = ca.read_login(OTHER, run)
        self.assertFalse(got.logged_in)
        self.assertIn("unexpected", got.error)

    def test_missing_cli(self):
        with mock.patch.object(ca.shutil, "which", return_value=None):
            self.assertIn("not on PATH", ca.read_login(OTHER).error)


class ConfigHomesTests(unittest.TestCase):
    def test_symlinked_home_is_listed_once_under_its_first_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / ".claude-real"
            (real / "projects").mkdir(parents=True)
            link = Path(tmp) / ".claude"
            link.symlink_to(real)
            self.assertEqual(ca.config_homes([link / "projects", real / "projects"]), [link])


class RenderAuthTests(unittest.TestCase):
    def test_logged_in_far_off_has_no_hint(self):
        text = "\n".join(cw.render_auth([login(29)], NOW))
        self.assertIn("✓ ~/.claude", text)
        self.assertIn("me@example.com · Max 5x · ends", text)
        self.assertIn("(in 29d 00h)", text)
        self.assertNotIn("run:", text)

    def test_ending_within_a_week_shows_the_login_command(self):
        text = "\n".join(cw.render_auth([login(5)], NOW))
        self.assertIn("run: claude auth login", text)

    def test_logged_out_and_expired_show_a_cross(self):
        out = ca.Login(OTHER, False)
        text = "\n".join(cw.render_auth([out, login(-1)], NOW))
        self.assertIn("✗ /tmp/elsewhere/.claude-work", text)
        self.assertIn(f"run: CLAUDE_CONFIG_DIR={OTHER} claude auth login", text)
        self.assertIn("sign-in ended 1d 00h ago", text)

    def test_colour_thresholds(self):
        self.assertEqual(cw._sign_in_colour(2 * 86400), cw.RED)
        self.assertEqual(cw._sign_in_colour(3 * 86400), cw.ORANGE)
        self.assertEqual(cw._sign_in_colour(7 * 86400), cw.GREEN)

    def test_no_escape_codes_without_colour(self):
        text = "\n".join(cw.render_auth([login(2), ca.Login(OTHER, False)], NOW)) + cw.render_title()
        self.assertNotIn("\x1b[", text)

    def test_colour_paints_countdown(self):
        text = "\n".join(cw.render_auth([login(2)], NOW, colour=True))
        self.assertIn(f"{cw.RED}(in 2d 00h){cw.RESET}", text)


class TitleTests(unittest.TestCase):
    def state(self, remaining: int) -> cw.CacheState:
        return cw.CacheState(NOW.isoformat(), 3600, "1h", "e", remaining, remaining > 0, 0)

    def test_window_title_names_the_soonest_warm_cache(self):
        parent = cw.TreeNode(cw.SessionRow("a", "p", "", "", self.state(3000)))
        parent.children = [cw.TreeNode(cw.SessionRow("b", "p", "", "", self.state(125), "a"))]
        cold = cw.TreeNode(cw.SessionRow("c", "p", "", "", self.state(-5)))
        self.assertEqual(cw.window_title([cold, parent]), "claude-watch · 2m 05s warm")
        self.assertEqual(cw.window_title([cold]), "claude-watch · all cold")

    def test_days_in_durations(self):
        self.assertEqual(cw.format_duration(3 * 86400 + 3 * 3600), "3d 03h")


if __name__ == "__main__":
    unittest.main()
