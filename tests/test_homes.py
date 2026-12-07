"""Tests for multi-home scanning, de-duplication and T3 thread titles. No network, temp files only."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from claude_watch import cli as cw

T0 = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)
THREAD = "346ad184-6eda-492f-a9b5-29ff58d18d12"


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def user(at: datetime, text: str) -> str:
    return json.dumps({"type": "user", "timestamp": stamp(at), "message": {"role": "user", "content": text}})


def assistant(at: datetime) -> str:
    usage = {
        "cache_creation_input_tokens": 100,
        "cache_read_input_tokens": 0,
        "cache_creation": {"ephemeral_1h_input_tokens": 100, "ephemeral_5m_input_tokens": 0},
    }
    return json.dumps({"type": "assistant", "timestamp": stamp(at), "message": {"usage": usage}})


def make_t3_db(path: Path, rows: dict[str, str]) -> None:
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, title TEXT)")
    connection.executemany("INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)", rows.items())
    connection.commit()
    connection.close()


class T3TitleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "statev2.sqlite"
        make_t3_db(self.db, {THREAD: "Compare Renting or Selling the House", "other-thread": "Other"})

    def tearDown(self):
        self._tmp.cleanup()

    def test_titles_read_by_thread_id(self):
        self.assertEqual(cw.t3_thread_titles(self.db, [THREAD]), {THREAD: "Compare Renting or Selling the House"})

    def test_missing_database_gives_no_titles(self):
        self.assertEqual(cw.t3_thread_titles(Path("/nonexistent/statev2.sqlite"), [THREAD]), {})

    def test_unknown_thread_gives_no_title(self):
        self.assertEqual(cw.t3_thread_titles(self.db, ["not-a-thread"]), {})

    def test_database_is_not_modified(self):
        before = self.db.read_bytes()
        cw.t3_thread_titles(self.db, [THREAD])
        self.assertEqual(self.db.read_bytes(), before)

    def test_corrupt_database_gives_no_titles(self):
        bad = Path(self._tmp.name) / "bad.sqlite"
        bad.write_bytes(b"not a database")
        self.assertEqual(cw.t3_thread_titles(bad, [THREAD]), {})


class TwoHomesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.home_a = base / "claude" / "projects"
        self.home_b = base / "claude-work" / "projects"
        self.db = base / "statev2.sqlite"
        make_t3_db(self.db, {THREAD: "Compare Renting or Selling the House"})
        self.now_ts = datetime.now(UTC).timestamp()

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, home: Path, sid: str, lines: list[str]) -> Path:
        path = home / "-home-me-src-github-demo" / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n")
        return path

    def test_session_in_both_homes_is_counted_once(self):
        lines = [user(T0, "hi"), assistant(T0)]
        self._write(self.home_a, "dup00001", lines)
        self._write(self.home_b, "dup00001", lines)
        roots = cw.build_tree([self.home_a, self.home_b], T0, 3600, self.now_ts, self.db)
        self.assertEqual([r.row.session_id for r in roots], ["dup00001"])

    def test_parent_found_in_second_home(self):
        self._write(self.home_b, "parent01", [user(T0, "hi"), assistant(T0)])
        sub = self.home_a / "-home-me-src-github-demo" / "parent01" / "subagents" / "agent-sub1.jsonl"
        sub.parent.mkdir(parents=True)
        sub.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "timestamp": stamp(T0),
                    "message": {
                        "usage": {"cache_creation_input_tokens": 5, "cache_creation": {"ephemeral_1h_input_tokens": 5}}
                    },
                }
            )
            + "\n"
        )
        roots = cw.build_tree([self.home_a, self.home_b], T0, 3600, self.now_ts, self.db)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0].row.session_id, "parent01")
        self.assertEqual([c.row.session_id for c in roots[0].children], ["sub1"])

    def test_t3_group_takes_title_from_database(self):
        self._write(
            self.home_a, "t3sess01", [user(T0, f'[T3 Code: the agent in T3 thread "{THREAD}" sent this'), assistant(T0)]
        )
        roots = cw.build_tree([self.home_a], T0, 3600, self.now_ts, self.db)
        self.assertEqual(roots[0].row.title, "Compare Renting or Selling the House")
        self.assertEqual(roots[0].row.session_id, THREAD[:8])
        self.assertEqual([c.row.session_id for c in roots[0].children], ["t3sess01"])

    def test_t3_group_falls_back_when_title_missing(self):
        self._write(
            self.home_a,
            "t3sess02",
            [
                user(
                    T0,
                    f'[T3 Code: the agent in T3 thread "{"f" * 8}-{"f" * 4}-{"f" * 4}-{"f" * 4}-{"f" * 12}" sent this',
                ),
                assistant(T0),
            ],
        )
        roots = cw.build_tree([self.home_a], T0, 3600, self.now_ts, self.db)
        self.assertEqual(roots[0].row.title, cw.UNTITLED_THREAD)


if __name__ == "__main__":
    unittest.main()
