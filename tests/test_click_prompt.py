"""Mouse clicks on a sign-in hint, launching the login in the right terminal, and the long back-off prompt. Offline."""

from __future__ import annotations

import io
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from claude_watch import auth as claude_auth
from claude_watch import cli as cw
from claude_watch import launch, settings, term
from claude_watch import usage as pu

NOW = datetime(2026, 12, 7, 5, 0, 0, tzinfo=UTC)


class MouseParseTests(unittest.TestCase):
    def setUp(self):
        self.r, self.w = os.pipe()
        self.addCleanup(os.close, self.r)
        self.addCleanup(os.close, self.w)

    def keys(self, data: bytes) -> list[str]:
        t = term.LiveTerminal(io.StringIO(), self.r, mouse=True)
        os.write(self.w, data)
        t._read_input()
        return list(t._pending)

    def test_left_press_is_a_click_and_release_wheel_and_motion_are_not(self):
        self.assertEqual(self.keys(b"\x1b[<0;12;5M\x1b[<0;12;5m"), ["click:12:5"])
        self.assertEqual(self.keys(b"\x1b[<64;3;3M\x1b[<65;3;3M"), [])  # wheel
        self.assertEqual(self.keys(b"\x1b[<32;3;3M"), [])  # motion with a button held
        self.assertEqual(self.keys(b"\x1b[<2;3;3M"), [])  # right button
        self.assertEqual(self.keys(b"\x1b[<4;7;2M"), ["click:7:2"])  # shift-click still counts

    def test_keys_around_a_click_survive(self):
        self.assertEqual(self.keys(b"j\x1b[<0;1;1Mk\x1b[A"), ["j", "click:1:1", "k", "up"])

    def test_mouse_mode_is_turned_on_and_off_only_when_asked(self):
        out = io.StringIO()
        with term.LiveTerminal(out, self.r, mouse=True):
            pass
        self.assertIn("\033[?1000h\033[?1006h", out.getvalue())
        self.assertIn("\033[?1006l\033[?1000l", out.getvalue())
        plain = io.StringIO()
        with term.LiveTerminal(plain, self.r):
            pass
        self.assertNotIn("?1000", plain.getvalue())


class PromptKeyTests(unittest.TestCase):
    def asked(self) -> cw.ViewState:
        return cw.ViewState(prompt=cw.Prompt("Ask less often?", 10))

    def press(self, state: cw.ViewState, *keys: str) -> cw.ViewState:
        for key in keys:
            state = cw.handle_key(state, key)
        return state

    def test_yes_and_enter_take_the_default(self):
        for key in ("y", "Y", "\n", "\r"):
            state = self.press(self.asked(), key)
            self.assertIsNone(state.prompt)
            self.assertEqual(state.answer, 10)

    def test_a_typed_value_wins_and_backspace_edits_it(self):
        state = self.press(self.asked(), "1", "5", "\x7f", "2", "\n")
        self.assertEqual(state.answer, 12)

    def test_no_and_esc_decline_and_q_still_quits(self):
        for key in ("n", "N", "esc"):
            state = self.press(self.asked(), key)
            self.assertTrue(state.declined)
            self.assertIsNone(state.prompt)
            self.assertIsNone(state.answer)
        self.assertTrue(self.press(self.asked(), "q").quit)

    def test_other_keys_do_nothing_while_asking(self):
        state = self.press(self.asked(), "c", "j", "x")
        self.assertEqual(state.prompt, self.asked().prompt)
        self.assertFalse(state.hide_cold)

    def test_typed_value_is_echoed(self):
        self.assertTrue(self.press(self.asked(), "2", "0").prompt.line().endswith("[Y/n/minutes]: 20_"))

    def test_click_is_recorded_with_or_without_a_prompt(self):
        self.assertEqual(cw.handle_key(cw.ViewState(), "click:4:9").click, (4, 9))
        self.assertEqual(cw.handle_key(self.asked(), "click:4:9").click, (4, 9))


class LongBackoffQuestionTests(unittest.TestCase):
    def view(self, backoff):
        return pu.UsageView((), NOW, "WARNING", retry_at=NOW + timedelta(hours=1), backoff=backoff)

    def test_asks_for_double_the_interval_once_a_wait_is_an_hour(self):
        with mock.patch.dict("os.environ"):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            question = cw.long_backoff_question(self.view(3600), [], 300)
        self.assertEqual(question.default, 10)
        self.assertIn("every 10m instead of 5m", question.question)
        self.assertIn("~/.claude", question.question)

    def test_shorter_waits_and_other_failures_ask_nothing(self):
        self.assertIsNone(cw.long_backoff_question(self.view(2400), [], 300))
        self.assertIsNone(cw.long_backoff_question(self.view(None), [], 300))
        self.assertIsNone(cw.long_backoff_question(None, [], 300))

    def test_another_accounts_long_wait_asks_too(self):
        other = pu.AccountUsage(Path.home() / ".claude-work", self.view(7200))
        question = cw.long_backoff_question(self.view(None), [other], 600)
        self.assertIn("~/.claude-work", question.question)
        self.assertEqual(question.default, 20)


class LoginAtTests(unittest.TestCase):
    def setUp(self):
        home = Path.home()
        self.logins = [
            claude_auth.Login(home / ".claude", True, email="me@example.com", expires_at=NOW + timedelta(days=20)),
            claude_auth.Login(home / ".claude-ei", False, email="ei@example.org", expired=True),
        ]
        self.view = pu.UsageView((pu.Window("Session", 10, NOW + timedelta(hours=2)),), NOW)

    def find(self, frame: str, text: str) -> tuple[int, int]:
        """(column, row) of the first cell of `text` in the frame, 1-based."""
        for row, line in enumerate(cw._ANSI.sub("", frame).split("\n"), 1):
            if text in line:
                return cw.visible_width(line[: line.index(text)]) + 1, row
        raise AssertionError(f"{text!r} not on screen")

    def test_click_on_the_hint_finds_its_home_at_every_layout(self):
        for width, colour in ((180, True), (180, False), (100, True), (80, False)):
            frame = cw.compose_frame(now=NOW, width=width, colour=colour, roots=[], view=self.view, logins=self.logins)
            column, row = self.find(frame, "run: ")
            for offset in (0, 6, 20):
                found = cw.login_at(frame, column + offset, row, self.logins)
                self.assertEqual(found.home, self.logins[1].home, (width, colour, offset))
            self.assertIsNone(cw.login_at(frame, column - 2, row, self.logins))
            self.assertIsNone(cw.login_at(frame, column, row - 1, self.logins))

    def test_clicks_off_screen_find_nothing(self):
        frame = cw.compose_frame(now=NOW, width=120, colour=False, roots=[], view=self.view, logins=self.logins)
        self.assertIsNone(cw.login_at(frame, 1, 999, self.logins))
        self.assertIsNone(cw.login_at(frame, 1, 0, self.logins))


class LaunchTests(unittest.TestCase):
    def test_terminal_kind_most_specific_first(self):
        self.assertEqual(launch.terminal_kind({"TMUX": "/tmp/x", "REX_BLOCK": "b", "TERM_PROGRAM": "rex"}), "tmux")
        self.assertEqual(launch.terminal_kind({"REX_BLOCK": "block:1", "TERM_PROGRAM": "rex"}), "rex")
        self.assertEqual(launch.terminal_kind({"TERM_PROGRAM": "iTerm.app"}), "iterm")
        self.assertEqual(launch.terminal_kind({"ITERM_SESSION_ID": "w0t0p0:AB"}), "iterm")
        self.assertEqual(launch.terminal_kind({"TERM_PROGRAM": "Apple_Terminal"}), "apple")
        self.assertIsNone(launch.terminal_kind({"TERM_PROGRAM": "ghostty"}))

    def test_login_argv_unsets_the_variable_only_for_the_default_home(self):
        with mock.patch.object(launch.shutil, "which", return_value="/bin/claude"):
            self.assertEqual(
                launch.login_argv(claude_auth.DEFAULT_CONFIG),
                ["/usr/bin/env", "-u", "CLAUDE_CONFIG_DIR", "/bin/claude", "auth", "login"],
            )
            other = Path.home() / ".claude-ei"
            self.assertEqual(launch.login_argv(other)[1], f"CLAUDE_CONFIG_DIR={other}")

    def test_script_runs_the_command_from_its_folder_and_waits(self):
        script = launch.write_script(["/usr/bin/env", "A=it's", "true"], Path("/tmp/a b"), "t")
        self.addCleanup(lambda: __import__("shutil").rmtree(script.parent, ignore_errors=True))
        text = script.read_text()
        self.assertIn("cd '/tmp/a b' || exit 1", text)
        self.assertIn("/usr/bin/env 'A=it'\"'\"'s' true", text)
        self.assertIn("read -r _", text)
        self.assertEqual(script.stat().st_mode & 0o777, 0o700)

    def test_launch_commands_target_this_terminal(self):
        script = Path("/tmp/x/run.sh")
        tmux = launch.launch_command(script, {"TMUX": "1"})
        self.assertEqual(tmux[1:3], ["split-window", "-v"])
        rex = launch.launch_command(script, {"REX_BLOCK": "block:abc"})
        self.assertEqual(rex[1:4], ["run", "-b", "block:abc"])
        self.assertEqual(rex[-1], str(script))
        iterm = launch.launch_command(script, {"TERM_PROGRAM": "iTerm.app", "ITERM_SESSION_ID": "w0t1p0:XYZ"})
        self.assertEqual(iterm[0], "/usr/bin/osascript")
        self.assertIn('unique id of s is "XYZ"', iterm[2])
        self.assertIn('split horizontally with default profile command "/tmp/x/run.sh"', iterm[2])
        apple = launch.launch_command(script, {"TERM_PROGRAM": "Apple_Terminal"})
        self.assertIn("do script", apple[2])
        self.assertIsNone(launch.launch_command(script, {}))

    def test_open_in_terminal_reports_where_or_none_and_cleans_up_on_failure(self):
        ok = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        self.assertEqual(launch.open_in_terminal(["true"], Path("/"), "t", {"REX_BLOCK": "b"}, ok), "Rex")
        script = Path(ok.call_args.args[0][-1])
        self.addCleanup(lambda: __import__("shutil").rmtree(script.parent, ignore_errors=True))
        failed = mock.Mock(return_value=subprocess.CompletedProcess([], 1, "", "no"))
        self.assertIsNone(launch.open_in_terminal(["true"], Path("/"), "t", {"TMUX": "1"}, failed))
        self.assertFalse(Path(failed.call_args.args[0][-1]).parent.exists())
        self.assertIsNone(launch.open_in_terminal(["true"], Path("/"), "t", {}, ok))


class SettingsTests(unittest.TestCase):
    def test_round_trip_and_bad_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c" / "config.json"
            self.assertIsNone(settings.usage_interval(path))
            settings.save({"usage_interval": 600}, path)
            settings.save({"other": 1}, path)
            self.assertEqual(settings.usage_interval(path), 600)
            self.assertEqual(settings.load(path)["other"], 1)
            for bad in ('{"usage_interval": true}', '{"usage_interval": -5}', "[]", "not json"):
                path.write_text(bad)
                self.assertIsNone(settings.usage_interval(path))

    def test_xdg_config_home_is_honoured(self):
        with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": "/x/y"}):
            self.assertEqual(settings.config_path(), Path("/x/y/claude-watch/config.json"))

    def test_saved_interval_is_used_and_a_flag_wins(self):
        seen = []

        def capture(args, homes):
            seen.append(args.usage_interval)
            return 0

        with (
            mock.patch.object(settings, "usage_interval", return_value=900),
            mock.patch.object(cw, "run_tmux", side_effect=capture),
        ):
            cw.main(["--tmux"])
            cw.main(["--tmux", "--usage-interval", "400"])
            cw.main(["--tmux", "--usage-interval", "60"])
        self.assertEqual(seen, [900, 400, pu.MIN_INTERVAL])
        with (
            mock.patch.object(settings, "usage_interval", return_value=None),
            mock.patch.object(cw, "run_tmux", side_effect=capture),
        ):
            cw.main(["--tmux"])
            cw.main(["--tmux", "--usage-interval", "300"])
        self.assertEqual(seen[3:], [600, 300])  # ten minutes by default; five is the least allowed


if __name__ == "__main__":
    unittest.main()
