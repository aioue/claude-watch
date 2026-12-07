"""A thread's own conversation is shown once, as the group parent. No network, temp files only."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from claude_watch import cli as cw

T0 = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)
THREAD = "346ad184-6eda-492f-a9b5-29ff58d18d12"
TITLE = "Compare Renting or Selling the House"


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def assistant(at: datetime) -> str:
    usage = {
        "cache_creation_input_tokens": 100,
        "cache_read_input_tokens": 0,
        "cache_creation": {"ephemeral_1h_input_tokens": 100, "ephemeral_5m_input_tokens": 0},
    }
    return json.dumps({"type": "assistant", "timestamp": stamp(at), "message": {"usage": usage}})


def t3_record(thread: str) -> str:
    return json.dumps(
        {
            "type": "user",
            "entrypoint": "t3-code",
            "timestamp": stamp(T0),
            "message": {"role": "user", "content": f'{{"parentThreadId":"{thread}"}}'},
        }
    )


class MergeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.proj = base / "projects" / "-home-me-src-github-demo"
        self.proj.mkdir(parents=True)
        self.db = base / "statev2.sqlite"
        import sqlite3

        connection = sqlite3.connect(self.db)
        connection.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, title TEXT)")
        connection.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)", (THREAD, TITLE))
        connection.commit()
        connection.close()
        self.now_ts = datetime.now(UTC).timestamp()

    def tearDown(self):
        self._tmp.cleanup()

    def _session(self, sid: str, lines: list[str]) -> None:
        (self.proj / f"{sid}.jsonl").write_text("\n".join(lines) + "\n")

    def test_thread_conversation_is_the_group_parent_not_a_duplicate(self):
        # The Claude-side conversation of the thread: titled like the thread, names it in T3 records.
        self._session(
            "conv0001",
            [json.dumps({"type": "custom-title", "customTitle": TITLE}), t3_record(THREAD), assistant(T0)],
        )
        # A research child that was started from that thread.
        self._session(
            "child001",
            [
                json.dumps({"type": "custom-title", "customTitle": "Research: tax"}),
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": stamp(T0),
                        "message": {
                            "role": "user",
                            "content": f'[T3 Code: the agent in T3 thread "{THREAD}" sent this message]',
                        },
                    }
                ),
                assistant(T0),
            ],
        )
        roots = cw.build_tree([self.proj.parent], T0, 3600, self.now_ts, self.db)
        self.assertEqual(len(roots), 1, [r.row.title for r in roots])
        group = roots[0]
        self.assertEqual(group.row.title, TITLE)
        self.assertEqual(group.row.session_id, "conv0001")  # the real session, with its cache state
        self.assertIsNotNone(group.row.state)
        self.assertEqual([c.row.session_id for c in group.children], ["child001"])

    def test_same_title_without_thread_mention_is_not_merged(self):
        self._session("plain001", [json.dumps({"type": "custom-title", "customTitle": TITLE}), assistant(T0)])
        self._session(
            "child002",
            [
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": stamp(T0),
                        "message": {
                            "role": "user",
                            "content": f'[T3 Code: the agent in T3 thread "{THREAD}" sent this message]',
                        },
                    }
                ),
                assistant(T0),
            ],
        )
        roots = cw.build_tree([self.proj.parent], T0, 3600, self.now_ts, self.db)
        self.assertEqual(len(roots), 2)
        group = next(r for r in roots if r.row.session_id == THREAD[:8])
        self.assertIsNone(group.row.state)


if __name__ == "__main__":
    unittest.main()
