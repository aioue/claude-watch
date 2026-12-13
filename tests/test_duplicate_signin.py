"""Blocking a sign-in that lands on an account another home already uses, and the poll time in the title. Offline."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from claude_watch import auth as claude_auth
from claude_watch import cli as cw
from claude_watch import launch
from claude_watch import usage as pu

NOW = datetime(2026, 12, 7, 5, 0, 0, tzinfo=UTC)
HOME = Path.home()


def signed_in(name: str, email: str, org: str = "org-1") -> claude_auth.Login:
    return claude_auth.Login(HOME / name, True, email=email, org_id=org, expires_at=NOW + timedelta(days=20))


class DuplicateTests(unittest.TestCase):
    def test_same_email_and_org_is_a_duplicate_of_the_first(self):
        logins = [signed_in(".claude-biofair", "Tom@biofair.uk"), signed_in(".claude-ei", "tom@biofair.uk")]
        self.assertEqual(claude_auth.duplicates(logins), {HOME / ".claude-ei": HOME / ".claude-biofair"})

    def test_same_email_in_another_org_is_a_different_account(self):
        logins = [signed_in(".claude", "a@b.c", "personal"), signed_in(".claude-team", "a@b.c", "team")]
        self.assertEqual(claude_auth.duplicates(logins), {})

    def test_signed_out_homes_are_never_duplicates(self):
        logins = [signed_in(".claude", "a@b.c"), claude_auth.Login(HOME / ".claude-ei", False, email="a@b.c")]
        self.assertEqual(claude_auth.duplicates(logins), {})

    def test_sign_in_box_flags_the_duplicate_with_how_to_sign_it_out(self):
        logins = [signed_in(".claude-biofair", "tom@biofair.uk"), signed_in(".claude-ei", "tom@biofair.uk")]
        text = "\n".join(cw.render_auth(logins, NOW, False, 120))
        self.assertIn("! ~/.claude-ei", text)
        self.assertIn("same account as ~/.claude-biofair", text)
        self.assertIn("sign out: CLAUDE_CONFIG_DIR=~/.claude-ei claude auth logout", text)

    def test_a_click_on_the_sign_out_hint_starts_no_login(self):
        logins = [signed_in(".claude-biofair", "tom@biofair.uk"), signed_in(".claude-ei", "tom@biofair.uk")]
        frame = "\n".join(cw.render_auth(logins, NOW, False, 120))
        row = next(i for i, line in enumerate(frame.split("\n"), 1) if "sign out:" in line)
        for column in range(1, 121):
            self.assertIsNone(cw.login_at(frame, column, row, logins))


class RememberTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "accounts.json"

    def test_records_each_homes_account_and_fills_it_back_after_a_sign_out(self):
        claude_auth.remember([signed_in(".claude-ei", "tom@earlham.ac.uk")], self.path)
        after = claude_auth.remember([claude_auth.Login(HOME / ".claude-ei", False)], self.path)
        self.assertEqual(after[0].known_email, "tom@earlham.ac.uk")
        row = "\n".join(cw.render_auth(after, NOW, False, 100))
        self.assertIn("tom@earlham.ac.uk · not logged in", row)  # the row names the account it is for
        self.assertIn("run: CLAUDE_CONFIG_DIR=~/.claude-ei claude auth login\n", row + "\n")  # the hint stays short
        self.assertEqual(
            claude_auth.login_hint(after[0]),
            "CLAUDE_CONFIG_DIR=~/.claude-ei claude auth login --email tom@earlham.ac.uk",
        )

    def test_a_mistaken_sign_in_is_not_recorded_and_the_hint_keeps_the_right_account(self):
        claude_auth.remember([signed_in(".claude-ei", "tom@earlham.ac.uk")], self.path)
        logins = [signed_in(".claude-biofair", "tom@biofair.uk"), signed_in(".claude-ei", "tom@biofair.uk")]
        after = claude_auth.remember(logins, self.path)
        self.assertEqual(json.loads(self.path.read_text())[str(HOME / ".claude-ei")], "tom@earlham.ac.uk")
        self.assertIn("--email tom@earlham.ac.uk", claude_auth.login_hint(after[1]))

    def test_writes_only_when_something_changed(self):
        claude_auth.remember([signed_in(".claude", "a@b.c")], self.path)
        written = self.path.stat().st_mtime_ns
        with mock.patch.object(Path, "replace", side_effect=AssertionError("no write")):
            claude_auth.remember([signed_in(".claude", "a@b.c")], self.path)
        self.assertEqual(self.path.stat().st_mtime_ns, written)

    def test_unreadable_file_is_empty(self):
        self.path.write_text("not json")
        self.assertEqual(
            claude_auth.remember([claude_auth.Login(HOME / ".claude", False)], self.path)[0].known_email, ""
        )

    def test_read_login_keeps_the_organisation(self):
        status = json.dumps({"loggedIn": True, "email": "a@b.c", "orgId": "org-9"})
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, status, ""))
        with mock.patch.object(claude_auth.shutil, "which", return_value="/bin/claude"):
            self.assertEqual(claude_auth.read_login(HOME / ".claude-x", runner).org_id, "org-9")


class LoginLaunchTests(unittest.TestCase):
    def test_login_argv_fills_the_email(self):
        with mock.patch.object(launch.shutil, "which", return_value="/bin/claude"):
            argv = launch.login_argv(HOME / ".claude-ei", "tom@earlham.ac.uk")
        self.assertEqual(argv[-3:], ["login", "--email", "tom@earlham.ac.uk"])

    def test_no_guard_when_no_other_home_is_signed_in(self):
        self.assertIsNone(launch.guard_argv(HOME / ".claude-ei", []))

    def test_script_runs_the_guard_only_after_a_successful_login(self):
        script = launch.write_script(["true"], Path("/"), "t", after=["/usr/bin/guard", "x y"])
        self.addCleanup(shutil.rmtree, script.parent, True)
        self.assertIn("if [ \"$status\" -eq 0 ]; then /usr/bin/guard 'x y'; status=$?; fi", script.read_text())


class GuardTests(unittest.TestCase):
    """The guard code itself, against a fake `claude` that reports a chosen account and records a logout."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name)
        self.log = self.folder / "calls.log"
        self.claude = self.folder / "claude"

    def run_guard(self, email: str, org: str, taken: list[tuple[str, str, str]]) -> subprocess.CompletedProcess:
        status = json.dumps({"loggedIn": True, "email": email, "orgId": org})
        self.claude.write_text(
            f'#!/bin/sh\necho "$CLAUDE_CONFIG_DIR $*" >> {self.log}\n[ "$2" = status ] && echo \'{status}\'\nexit 0\n'
        )
        self.claude.chmod(0o755)
        spec = {"config_dir": "/h/.claude-ei", "claude": str(self.claude), "taken": taken}
        return subprocess.run(
            [sys.executable, "-I", "-c", launch.GUARD, json.dumps(spec)], capture_output=True, text=True, check=False
        )

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    def test_duplicate_is_signed_out_with_a_reason(self):
        result = self.run_guard("Tom@biofair.uk", "org-1", [["tom@biofair.uk", "org-1", "~/.claude-biofair"]])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls(), ["/h/.claude-ei auth status --json", "/h/.claude-ei auth logout"])
        self.assertIn("the account ~/.claude-biofair already uses", result.stdout)

    def test_a_new_account_is_left_signed_in(self):
        result = self.run_guard("tom@earlham.ac.uk", "org-2", [["tom@biofair.uk", "org-1", "~/.claude-biofair"]])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.calls(), ["/h/.claude-ei auth status --json"])

    def test_same_email_in_another_org_is_left_signed_in(self):
        result = self.run_guard("tom@biofair.uk", "org-2", [["tom@biofair.uk", "org-1", "~/.claude-biofair"]])
        self.assertEqual(result.returncode, 0)


class TitleTests(unittest.TestCase):
    def test_poll_interval_replaces_the_clock_while_usage_shows(self):
        view = pu.UsageView((pu.Window("Session", 10, NOW + timedelta(hours=2)),), NOW)
        frame = cw.compose_frame(now=NOW, width=120, colour=False, roots=[], view=view, usage_interval=600)
        self.assertTrue(frame.split("\n")[0].endswith("poll 10m"))
        clock = NOW.astimezone().strftime("%H:%M")
        self.assertTrue(cw.compose_frame(now=NOW, width=120, colour=False, roots=[]).split("\n")[0].endswith(clock))


if __name__ == "__main__":
    unittest.main()
