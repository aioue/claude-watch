"""The `U` update check, the restart command, the hint wrapping and the User-Agent version. Offline."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from claude_watch import cli as cw
from claude_watch import update
from claude_watch import usage as pu


def runner_for(answers: dict[str, tuple[int, str]]):
    """A fake subprocess.run: the first key found in the joined argv picks (returncode, stdout). Records calls."""
    calls: list[list[str]] = []

    def run(argv, **_kwargs):
        calls.append(list(argv))
        joined = " ".join(argv)
        for key, (code, out) in answers.items():
            if key in joined:
                return subprocess.CompletedProcess(argv, code, out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    run.calls = calls
    return run


class DetectTests(unittest.TestCase):
    def test_homebrew_cellar(self):
        found = update.detect(Path("/opt/homebrew/Cellar/claude-watch/1.1.5/libexec/claude_watch"), "/opt/x")
        self.assertEqual(found, update.Install("brew", Path("/opt/homebrew")))

    def test_git_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / "pyproject.toml").write_text("")
            package = root / "src" / "claude_watch"
            package.mkdir(parents=True)
            self.assertEqual(update.detect(package, "/whatever"), update.Install("git", root))

    def test_uv_pipx_and_other(self):
        package = Path("/nowhere/site-packages/claude_watch")
        self.assertEqual(update.detect(package, "/x/uv-tools/claude-watch").kind, "uv")
        self.assertEqual(update.detect(package, "/home/u/.local/share/uv/tools/claude-watch").kind, "uv")
        self.assertEqual(update.detect(package, "/home/u/.local/pipx/venvs/claude-watch").kind, "pipx")
        self.assertEqual(update.detect(package, "/usr").kind, "other")


class ReleaseTests(unittest.TestCase):
    def opener(self, body: bytes):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = body
        return mock.Mock(return_value=response)

    def test_latest_release_strips_the_v(self):
        self.assertEqual(update.latest_release(self.opener(json.dumps({"tag_name": "v1.2.0"}).encode())), "1.2.0")

    def test_unreadable_release_is_none(self):
        self.assertIsNone(update.latest_release(self.opener(b"not json")))
        self.assertIsNone(update.latest_release(self.opener(b"{}")))
        self.assertIsNone(update.latest_release(mock.Mock(side_effect=OSError("down"))))

    def test_version_order(self):
        self.assertLess(update.version_key("1.1.5"), update.version_key("1.1.10"))


class CheckAndUpdateTests(unittest.TestCase):
    brew = update.Install("brew", Path("/opt/homebrew"))

    def test_up_to_date_runs_nothing(self):
        run = runner_for({})
        outcome = update.check_and_update("1.1.5", self.brew, run, latest=lambda: "1.1.5")
        self.assertFalse(outcome.restart)
        self.assertIn("up to date", outcome.message)
        self.assertEqual(run.calls, [])

    def test_brew_updates_the_tap_then_upgrades_and_restarts(self):
        run = runner_for({})
        outcome = update.check_and_update("1.1.5", self.brew, run, latest=lambda: "1.2.0")
        self.assertTrue(outcome.restart)
        self.assertEqual(run.calls[0], ["/opt/homebrew/bin/brew", "update", "--quiet"])
        self.assertEqual(run.calls[1], ["/opt/homebrew/bin/brew", "upgrade", "aioue/tap/claude-watch"])

    def test_failed_upgrade_does_not_restart(self):
        run = runner_for({"upgrade": (1, "Error: no such formula")})
        outcome = update.check_and_update("1.1.5", self.brew, run, latest=lambda: "1.2.0")
        self.assertFalse(outcome.restart)
        self.assertFalse(outcome.ok)
        self.assertIn("no such formula", outcome.message)

    def test_uv_and_pipx_reinstall_at_the_release_tag(self):
        for kind, tool in (("uv", "tool"), ("pipx", "install")):
            run = runner_for({})
            outcome = update.check_and_update("1.1.5", update.Install(kind), run, latest=lambda: "1.2.0")
            self.assertTrue(outcome.restart)
            self.assertIn(tool, run.calls[0])
            self.assertEqual(run.calls[0][-1], "git+https://github.com/aioue/claude-watch@v1.2.0")

    def test_unknown_install_only_reports(self):
        outcome = update.check_and_update("1.1.5", update.Install("other"), runner_for({}), latest=lambda: "1.2.0")
        self.assertFalse(outcome.restart)
        self.assertIn("1.2.0 is out", outcome.message)

    def test_no_release_info(self):
        outcome = update.check_and_update("1.1.5", self.brew, runner_for({}), latest=lambda: None)
        self.assertFalse(outcome.ok)


class GitUpdateTests(unittest.TestCase):
    root = Path("/src/claude-watch")
    install = update.Install("git", root)

    def check(self, answers, changed=False):
        run = runner_for(answers)
        fingerprint = (lambda: (0, 0)) if changed else (lambda: update.STARTED_WITH)
        never = mock.Mock(side_effect=AssertionError("a git checkout never asks GitHub releases"))
        return update.check_and_update("1.1.5", self.install, run, latest=never, fingerprint=fingerprint), run

    def test_behind_and_clean_pulls_and_restarts(self):
        outcome, run = self.check({"rev-list": (0, "3"), "status": (0, "")}, changed=True)
        self.assertTrue(outcome.restart)
        self.assertIn("pulled 3", outcome.message)
        self.assertIn(
            ["git", "-C", str(self.root), "pull", "--ff-only", "--quiet"],
            [c[:1] and ["git", *c[1:]] for c in run.calls],
        )

    def test_local_changes_are_never_pulled_over(self):
        outcome, run = self.check({"rev-list": (0, "2"), "status": (0, " M src/claude_watch/cli.py")})
        self.assertFalse(any("pull" in call for call in run.calls))
        self.assertIn("local changes", outcome.message)
        self.assertFalse(outcome.restart)

    def test_edited_code_on_disk_restarts_without_a_pull(self):
        outcome, run = self.check({"rev-list": (0, "0"), "status": (0, " M x")}, changed=True)
        self.assertTrue(outcome.restart)
        self.assertFalse(any("pull" in call for call in run.calls))

    def test_current_checkout_is_up_to_date(self):
        outcome, _ = self.check({"rev-list": (0, "0"), "status": (0, "")})
        self.assertFalse(outcome.restart)
        self.assertIn("up to date", outcome.message)

    def test_fetch_failure_is_reported(self):
        outcome, _ = self.check({"fetch": (1, "fatal: could not read from remote")})
        self.assertFalse(outcome.ok)
        self.assertIn("could not read", outcome.message)


class RestartCommandTests(unittest.TestCase):
    def test_brew_restarts_through_its_launcher_without_the_old_pythonpath(self):
        orig = ["/opt/homebrew/opt/python@3.14/bin/python3.14", "-m", "claude_watch", "--watch", "30"]
        env = {"PYTHONPATH": "/opt/homebrew/Cellar/claude-watch/1.1.5/libexec", "HOME": "/h"}
        restart = update.restart_command(update.Install("brew", Path("/opt/homebrew")), orig, "/py", env)
        self.assertEqual(restart.path, "/opt/homebrew/bin/claude-watch")
        self.assertEqual(restart.argv, ["/opt/homebrew/bin/claude-watch", "--watch", "30"])
        self.assertNotIn("PYTHONPATH", restart.env)
        self.assertEqual(restart.env["HOME"], "/h")

    def test_python_dash_m_runs_the_same_command_line(self):
        orig = ["/usr/bin/python3", "-m", "claude_watch", "--watch", "30"]
        env = {"PYTHONPATH": "/src"}
        restart = update.restart_command(update.Install("git", Path("/src")), orig, "/usr/bin/python3", env)
        self.assertEqual((restart.path, restart.argv, restart.env), ("/usr/bin/python3", orig, env))

    def test_console_script_is_run_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "claude-watch"
            script.write_text("#!/bin/sh\n")
            script.chmod(0o755)
            orig = ["/venv/bin/python", str(script), "--watch", "30"]
            restart = update.restart_command(update.Install("uv"), orig, "/venv/bin/python", {})
            self.assertEqual(restart.argv, [str(script), "--watch", "30"])

    def test_exec_flushes_then_replaces_the_process(self):
        restart = update.Restart("/bin/x", ["/bin/x", "a"], {"A": "1"})
        with mock.patch.object(os, "execve") as execve:
            restart.exec()
        execve.assert_called_once_with("/bin/x", ["/bin/x", "a"], {"A": "1"})


class KeyAndHintTests(unittest.TestCase):
    def test_capital_u_asks_for_an_update_and_lowercase_does_not(self):
        self.assertTrue(cw.handle_key(cw.ViewState(), "U").update)
        self.assertFalse(cw.handle_key(cw.ViewState(), "u").update)

    def test_u_is_in_the_help_line_only(self):
        self.assertIn("U check for an update", cw.HELP_LINE)
        self.assertNotIn("U ", cw.KEY_HINT)

    def test_hints_wrap_between_items_and_nothing_is_cut(self):
        for width in (60, 100, 180):
            lines = cw._wrap_hint(cw.HELP_LINE, width)
            self.assertTrue(all(cw.visible_width(line) <= width for line in lines), width)
            self.assertIn("U check for an update and restart into it", " ".join(lines))
        self.assertEqual(cw._wrap_hint("short", 80), ["short"])

    def test_help_line_with_u_shows_in_a_frame(self):
        frame = cw.compose_frame(
            now=cw.datetime.now(cw.UTC), width=120, colour=False, roots=[], ui=cw.ViewState(show_help=True)
        )
        self.assertIn("U check for an update and restart into it", frame)


class UserAgentTests(unittest.TestCase):
    def setUp(self):
        pu._version_from_cli = None
        self.addCleanup(setattr, pu, "_version_from_cli", None)

    def test_version_from_the_native_installs_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "versions" / "2.1.346"
            target.parent.mkdir()
            target.write_text("")
            link = Path(tmp) / "claude"
            link.symlink_to(target)
            run = mock.Mock(side_effect=AssertionError("the link is enough"))
            with mock.patch.object(pu.shutil, "which", return_value=str(link)):
                self.assertEqual(pu.claude_version(run), "2.1.346")
                self.assertEqual(pu.user_agent(), "claude-code/2.1.346")

    def test_other_installs_ask_the_cli_once(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "2.1.400 (Claude Code)\n", ""))
        with mock.patch.object(pu.shutil, "which", return_value="/usr/local/bin/claude"):
            self.assertEqual(pu.claude_version(run), "2.1.400")
            self.assertEqual(pu.claude_version(run), "2.1.400")
        self.assertEqual(run.call_count, 1)

    def test_unknown_version_falls_back(self):
        with mock.patch.object(pu.shutil, "which", return_value=None):
            self.assertEqual(pu.user_agent(), pu.USER_AGENT)
        failing = mock.Mock(return_value=subprocess.CompletedProcess([], 1, "", "boom"))
        with mock.patch.object(pu.shutil, "which", return_value="/usr/local/bin/claude"):
            self.assertIsNone(pu.claude_version(failing))

    def test_request_sends_it(self):
        seen = {}

        def opener(request, timeout):
            seen.update(request.header_items())
            response = mock.MagicMock()
            response.__enter__.return_value.read.return_value = b"{}"
            return response

        with mock.patch.object(pu, "user_agent", return_value="claude-code/9.9.9"):
            pu.fetch_usage("token", opener)
        self.assertEqual(seen["User-agent"], "claude-code/9.9.9")


if __name__ == "__main__":
    unittest.main()
