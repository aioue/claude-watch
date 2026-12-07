"""Title rebuilding, home discovery, expired sign-ins, Sign-in wrapping, thin bars and spacing. Offline."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from claude_watch import auth as ca
from claude_watch import cli as cw
from claude_watch import usage as pu

NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
CUT = "# Feasibility check: Google Translate's offline Kh..."
PROMPT = "# Feasibility check: Google Translate's offline Khmer packs, can we beat them?"


def write_transcript(path: Path, *lines: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")


def session_lines(prompt: str, title: str) -> list[dict]:
    stamp = NOW.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    usage = {
        "cache_creation_input_tokens": 100,
        "cache_read_input_tokens": 0,
        "cache_creation": {"ephemeral_1h_input_tokens": 100, "ephemeral_5m_input_tokens": 0},
    }
    return [
        {"type": "custom-title", "customTitle": title},
        {"type": "user", "timestamp": stamp, "message": {"role": "user", "content": prompt}},
        {"type": "assistant", "timestamp": stamp, "message": {"usage": usage}},
    ]


class ExpandTitleTests(unittest.TestCase):
    def test_rebuilt_when_the_first_line_starts_with_the_title(self):
        self.assertEqual(cw.expand_title(CUT, PROMPT), PROMPT)
        self.assertEqual(cw.expand_title(CUT.replace("...", "…"), PROMPT), PROMPT)

    def test_whitespace_is_ignored_in_the_comparison(self):
        self.assertEqual(cw.expand_title("  Fix the bug …  ", "  Fix the bug in parser  "), "Fix the bug in parser")

    def test_untouched_when_the_prefix_differs(self):
        self.assertEqual(cw.expand_title(CUT, "Something else entirely"), CUT)
        self.assertEqual(cw.expand_title(CUT, ""), CUT)

    def test_untouched_without_an_ellipsis(self):
        self.assertEqual(cw.expand_title("Phone Mic", "Phone Mic Slot and Routing"), "Phone Mic")

    def test_load_row_rebuilds_from_the_first_user_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "-home-me-src-github-demo" / "aaaaaaaa-0000.jsonl"
            write_transcript(path, *session_lines(PROMPT + "\nsecond line", CUT))
            self.assertEqual(cw.load_row(path, NOW).title, PROMPT)

    def test_load_row_keeps_a_title_that_does_not_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "-home-me-src-github-demo" / "aaaaaaaa-0000.jsonl"
            write_transcript(path, *session_lines("Unrelated prompt", CUT))
            self.assertEqual(cw.load_row(path, NOW).title, CUT)

    def test_row_json_does_not_carry_the_working_prompt(self):
        row = cw.SessionRow("a", "p", "t", "", None, first_prompt="x")
        self.assertNotIn("first_prompt", cw.node_to_dict(cw.TreeNode(row)))


class DiscoverHomesTests(unittest.TestCase):
    def test_symlink_deduped_and_json_files_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".claude-work" / "projects").mkdir(parents=True)
            (home / ".claude").symlink_to(home / ".claude-work")
            (home / ".claude-client").mkdir()
            (home / ".claude-client" / ".claude.json").write_text("{}")
            (home / ".claude-lab" / "projects").mkdir(parents=True)
            (home / ".claude-empty").mkdir()  # nothing in it: not a home
            (home / ".claude.json").write_text("{}")
            (home / ".claude.json.backup").write_text("{}")
            (home / ".claude-stray").write_text("a file, not a directory")
            with mock.patch.object(Path, "home", return_value=home):
                self.assertEqual(ca.discover_homes(), [home / ".claude", home / ".claude-client", home / ".claude-lab"])
                self.assertEqual(
                    cw.default_projects(),
                    [
                        home / ".claude" / "projects",
                        home / ".claude-client" / "projects",
                        home / ".claude-lab" / "projects",
                    ],
                )


def status_runner(json_payload: dict, text: str | None, calls: list | None = None):
    def run(cmd, **kw):
        if calls is not None:
            calls.append(cmd[-1])
        if cmd[-1] == "--json":
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(json_payload), stderr="")
        if text is None:
            raise OSError("no text")
        return subprocess.CompletedProcess(cmd, 0, stdout=text, stderr="")

    return run


OTHER = Path("/tmp/elsewhere/.claude-work")


class ExpiredTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(ca.shutil, "which", return_value="/usr/bin/claude")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_expired_login_and_email_come_from_the_text_status(self):
        text = "Login: Expired — log in again\nEmail: me@example.com\n"
        calls: list = []
        got = ca.read_login(OTHER, status_runner({"loggedIn": False}, text, calls))
        self.assertTrue(got.expired)
        self.assertFalse(got.logged_in)
        self.assertEqual(got.email, "me@example.com")
        self.assertEqual(calls, ["--json", "--text"])

    def test_text_lines_may_be_missing(self):
        got = ca.read_login(OTHER, status_runner({"loggedIn": False}, "Something else\n"))
        self.assertFalse(got.expired)
        self.assertEqual(got.email, "")
        got = ca.read_login(OTHER, status_runner({"loggedIn": False}, None))  # the text call fails
        self.assertFalse(got.expired)

    def test_never_logged_in_stays_not_logged_in(self):
        got = ca.read_login(OTHER, status_runner({"loggedIn": False}, "Login: Not logged in\n"))
        self.assertFalse(got.expired)

    def test_logged_in_does_not_run_the_text_status(self):
        calls: list = []
        ca.read_login(OTHER, status_runner({"loggedIn": True, "email": "a@b.c"}, "x", calls))
        self.assertEqual(calls, ["--json"])

    def test_read_logins_keeps_the_order(self):
        homes = [Path(f"/tmp/elsewhere/.claude-{n}") for n in "abcd"]
        got = ca.read_logins(homes, status_runner({"loggedIn": True, "email": "a@b.c"}, None))
        self.assertEqual([login.home for login in got], homes)

    def test_expired_row_text_and_colour(self):
        expired = ca.Login(OTHER, False, email="me@example.com", expired=True)
        plain = "\n".join(cw.render_auth([expired], NOW))
        self.assertIn(
            "✗ /tmp/elsewhere/.claude-work  me@example.com · sign-in expired · run: CLAUDE_CONFIG_DIR=", plain
        )
        coloured = "\n".join(cw.render_auth([expired], NOW, colour=True))
        self.assertIn(f"{cw.RED}✗{cw.RESET}", coloured)
        self.assertIn(f"{cw.RED}sign-in expired{cw.RESET}", coloured)
        never = "\n".join(cw.render_auth([ca.Login(OTHER, False)], NOW))
        self.assertIn("not logged in", never)
        self.assertNotIn("expired", never)

    def test_json_output_has_expired(self):
        self.assertTrue(cw.auth_to_dict([ca.Login(OTHER, False, expired=True)])[0]["expired"])


def logins() -> list[ca.Login]:
    home = Path.home()
    return [
        ca.Login(home / ".claude", True, "me@example.org", "Max 5x", NOW + timedelta(days=29)),
        ca.Login(home / ".claude-client", False, "me@example.com", expired=True),
        ca.Login(home / ".claude-lab", False, "you@example.net", expired=True),
    ]


class WrapTests(unittest.TestCase):
    def test_every_row_fits_and_nothing_is_cut_while_it_can_wrap(self):
        for inner in (90, 80, 79):
            rows = cw.render_auth(logins(), NOW, inner=inner)
            for row in rows:
                self.assertLessEqual(cw.visible_width(row), inner, (inner, row))
            text = "\n".join(rows)
            self.assertNotIn("…", text, inner)
            self.assertIn("me@example.org", text)
            self.assertIn("sign-in expired", text)

    def test_narrow_rows_still_fit(self):
        for inner in (70, 60, 56, 50, 45, 40):
            for row in cw.render_auth(logins(), NOW, inner=inner):
                self.assertLessEqual(cw.visible_width(row), inner, (inner, row))

    def test_continuation_rows_start_under_the_email(self):
        rows = cw.render_auth(logins(), NOW, inner=80)
        lead = len("✗ ~/.claude-client  ")
        first = next(i for i, row in enumerate(rows) if "client" in row.split("·")[0] and "✗" in row)
        self.assertIn("✗ ~/.claude-client  me@example.com · sign-in expired", rows[first])
        self.assertEqual(rows[first + 1], " " * lead + "run: CLAUDE_CONFIG_DIR=~/.claude-client claude auth login")
        self.assertNotEqual(rows[first + 1][lead], " ")

    def test_unlimited_width_keeps_one_row_per_home(self):
        self.assertEqual(len(cw.render_auth(logins(), NOW)), 3)

    def test_a_single_part_longer_than_the_space_is_truncated(self):
        rows = cw.render_auth(logins(), NOW, inner=40)
        self.assertTrue(any("…" in row for row in rows))  # the run: command alone is 58 cells
        for row in rows:
            self.assertLessEqual(cw.visible_width(row), 40)


def usage_view() -> pu.UsageView:
    windows = (
        pu.Window("Session", 70, NOW + timedelta(hours=2)),
        pu.Window("Fable", 20, NOW + timedelta(days=3)),
        pu.Window("Week", 64, NOW + timedelta(days=3)),
    )
    return pu.UsageView(windows, NOW)


class ComposeTests(unittest.TestCase):
    def frame(self, width: int, colour: bool, entries: list[ca.Login]) -> list[str]:
        out = cw.compose_frame(now=NOW, width=width, colour=colour, roots=[], view=usage_view(), logins=entries)
        return out.split("\n")

    def test_blank_line_under_the_title(self):
        lines = self.frame(100, False, logins())
        self.assertIn("claude-watch", lines[0])
        self.assertEqual(lines[1], "")
        self.assertTrue(lines[2].startswith("+-"))

    def test_side_by_side_pads_the_usage_box_when_sign_in_is_taller(self):
        lines = self.frame(175, False, logins())
        boxed = lines[2 : lines.index(next(line for line in lines if "Prompt cache" in line))]
        self.assertTrue(all(cw.visible_width(line) == 175 for line in boxed))
        usage_side = [line.split("||")[0] if "||" in line else line for line in boxed]
        self.assertGreater(len(boxed), 5)  # 3 usage rows, but Sign-in wraps to 5
        self.assertTrue(any(line.startswith("|  ") and line.strip("|").strip() == "" for line in usage_side))
        self.assertNotIn("…", "\n".join(boxed))

    def test_usage_box_takes_what_it_needs_not_a_fixed_share(self):
        lines = self.frame(175, False, logins())
        top = lines[2]
        usage_width = top.index("++") + 1
        self.assertLess(usage_width, 175 * 55 // 100)

    def test_every_boxed_line_is_exactly_the_width(self):
        for width in (45, 60, 90, 122, 150, 175, 200):
            for colour in (True, False):
                for line in self.frame(width, colour, logins()):
                    plain = ESCAPE.sub("", line)
                    if plain and plain[0] in "+|╭│╰":
                        self.assertEqual(cw.visible_width(plain), width, (width, colour, plain))


class SpacingTests(unittest.TestCase):
    def test_two_spaces_between_label_and_bar(self):
        body = cw.usage_body(usage_view(), NOW, False, cw.layout_for(100), 96)
        self.assertTrue(body[0].startswith("Session  " + "#"), body[0])
        self.assertTrue(body[1].startswith("Fable    #"), body[1])

    def test_bars_are_thin_lines_when_coloured(self):
        text = ESCAPE.sub("", "\n".join(cw.usage_body(usage_view(), NOW, True, cw.layout_for(100), 96)))
        self.assertNotIn("█", text)
        self.assertIn("━", text)


class T3FirstPromptTitleTests(unittest.TestCase):
    """A title cut short by T3 is rebuilt from the thread's first user message in T3's database."""

    def make_db(self, folder: Path) -> Path:
        import sqlite3  # noqa: PLC0415 - only these tests build a database

        db = folder / "state.sqlite"
        connection = sqlite3.connect(db)
        connection.execute(
            "CREATE TABLE orchestration_v2_projection_messages "
            "(message_id TEXT, thread_id TEXT, role TEXT, created_at TEXT, payload_json TEXT)"
        )
        rows = [
            ("m2", "t1", "user", "2026-12-01T10:05:00Z", {"text": "a later prompt"}),
            ("m1", "t1", "user", "2026-12-01T10:00:00Z", {"text": "# Feasibility check: offline Khmer model\n\nbody"}),
            ("m3", "t1", "assistant", "2026-12-01T09:00:00Z", {"text": "# Feasibility check: wrong"}),
        ]
        connection.executemany(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?)",
            [(m, t, r, c, json.dumps(payload)) for m, t, r, c, payload in rows],
        )
        connection.commit()
        connection.close()
        return db

    def test_first_user_line_rebuilds_a_cut_short_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.make_db(Path(tmp))
            self.assertEqual(cw.t3_first_prompts(db, ["t1"]), {"t1": "# Feasibility check: offline Khmer model"})
            row = cw.SessionRow("s1", "p", "# Feasibility check: offline Kh...", "", None, t3_threads=("t1",))
            out = cw._expand_from_t3([cw.TreeNode(row)], db)
            self.assertEqual(out[0].row.title, "# Feasibility check: offline Khmer model")

    def test_unrelated_or_whole_titles_are_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.make_db(Path(tmp))
            other = cw.SessionRow("s1", "p", "Something else...", "", None, t3_threads=("t1",))
            whole = cw.SessionRow("s2", "p", "Whole title", "", None, t3_threads=("t1",))
            out = cw._expand_from_t3([cw.TreeNode(other), cw.TreeNode(whole)], db)
            self.assertEqual([n.row.title for n in out], ["Something else...", "Whole title"])

    def test_missing_database_is_harmless(self):
        self.assertEqual(cw.t3_first_prompts(Path("/nonexistent/state.sqlite"), ["t1"]), {})


if __name__ == "__main__":
    unittest.main()
