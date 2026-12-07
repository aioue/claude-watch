"""Tests for request-start timing and T3-thread grouping in claude-watch. No network."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from claude_watch import cli as cw

T0 = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)
THREAD = "346ad184-6eda-492f-a9b5-29ff58d18d12"


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def user(at: datetime, text: str) -> str:
    return json.dumps({"type": "user", "timestamp": stamp(at), "message": {"role": "user", "content": text}})


def assistant(at: datetime, *, one_h: int = 0) -> str:
    usage = {
        "cache_creation_input_tokens": one_h,
        "cache_read_input_tokens": 0,
        "cache_creation": {"ephemeral_1h_input_tokens": one_h, "ephemeral_5m_input_tokens": 0},
    }
    return json.dumps({"type": "assistant", "timestamp": stamp(at), "message": {"usage": usage}})


def scan_of(lines: list[str]) -> cw._Scan:
    scan = cw._Scan()
    for line in lines:
        cw._ingest(scan, line.encode())
    return scan


class RequestStartTests(unittest.TestCase):
    def test_anchor_is_the_request_start_not_the_reply(self):
        # The reply finished 90 seconds after the request started; the 1h cache counts from the start.
        lines = [user(T0, "question"), assistant(T0 + timedelta(seconds=90), one_h=500)]
        state = cw._state_from_usage(scan_of(lines).usage_records, T0 + timedelta(minutes=10))
        self.assertEqual(state.anchor, T0.isoformat())
        self.assertEqual(state.remaining_seconds, 3600 - 600)

    def test_tool_result_resets_the_anchor(self):
        lines = [
            user(T0, "question"),
            assistant(T0 + timedelta(seconds=5), one_h=500),
            user(T0 + timedelta(minutes=20), "tool result"),
            assistant(T0 + timedelta(minutes=20, seconds=30), one_h=0),
        ]
        state = cw._state_from_usage(scan_of(lines).usage_records, T0 + timedelta(minutes=21))
        self.assertEqual(state.anchor, (T0 + timedelta(minutes=20)).isoformat())

    def test_reply_time_used_when_no_user_record_precedes(self):
        state = cw._state_from_usage(scan_of([assistant(T0, one_h=5)]).usage_records, T0)
        self.assertEqual(state.anchor, T0.isoformat())


class T3GroupingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.projects = Path(self._tmp.name) / "projects"
        self.proj = self.projects / "-home-me-src-github-demo"
        self.proj.mkdir(parents=True)
        self.now_ts = datetime.now(UTC).timestamp()

    def tearDown(self):
        self._tmp.cleanup()

    def _session(self, sid: str, sender: str | None, title: str) -> None:
        first = (
            f'[T3 Code: the agent in T3 thread "{THREAD}" sent this message, not the user.]\n\nAct as...'
            if sender
            else "a question from the user"
        )
        lines = [
            json.dumps({"type": "custom-title", "customTitle": title}),
            user(T0, first),
            assistant(T0 + timedelta(seconds=30), one_h=100),
        ]
        (self.proj / f"{sid}.jsonl").write_text("\n".join(lines) + "\n")

    def test_t3_sessions_group_under_thread_parent(self):
        self._session("aaaa1111", sender=True, title="Research: residence")
        self._session("bbbb2222", sender=True, title="Research: tax")
        self._session("cccc3333", sender=None, title="Plain session")
        roots = cw.build_tree(self.projects, T0, 3600, self.now_ts)
        groups = [r for r in roots if r.row.session_id == THREAD[:8]]
        self.assertEqual(len(groups), 1)
        self.assertEqual(sorted(c.row.title for c in groups[0].children), ["Research: residence", "Research: tax"])
        self.assertTrue(any(r.row.session_id == "cccc3333" for r in roots))

    def test_thread_detection_ignores_plain_sessions(self):
        self.assertIsNone(scan_of([user(T0, "hello")]).thread)
        self.assertEqual(
            scan_of([user(T0, f'[T3 Code: the agent in T3 thread "{THREAD}" sent')]).thread,
            THREAD,
        )

    def test_group_sorts_by_most_urgent_member(self):
        self._session("dddd4444", sender=True, title="Research: late")
        roots = cw.build_tree(self.projects, T0 + timedelta(minutes=1), 3600, self.now_ts)
        self.assertEqual(len(roots), 1)
        self.assertIsNotNone(cw._group_key(roots[0]))


if __name__ == "__main__":
    unittest.main()
