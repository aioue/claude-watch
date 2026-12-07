"""Refresh behaviour: usage caching and back-off, transcript re-reads, the piped --watch loop.

Behaviour-level only (public entry points, fakes for the network and the Keychain), so the refresh
internals can change underneath. Offline; temp dirs only.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from claude_watch import cli as cw
from claude_watch import usage as pu

NOW = datetime.now(UTC).replace(microsecond=0)  # build_tree windows by file mtime, so use real time
SAMPLE = {
    "five_hour": {"utilization": 40, "resets_at": (NOW + timedelta(hours=2)).isoformat()},
    "seven_day": {"utilization": 9, "resets_at": (NOW + timedelta(days=2)).isoformat()},
}
NEWER = {**SAMPLE, "five_hour": {**SAMPLE["five_hour"], "utilization": 41}}


def turn(at: datetime) -> str:
    usage = {
        "cache_creation_input_tokens": 100,
        "cache_read_input_tokens": 0,
        "cache_creation": {"ephemeral_1h_input_tokens": 100, "ephemeral_5m_input_tokens": 0},
    }
    stamp = at.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return json.dumps({"type": "assistant", "timestamp": stamp, "message": {"usage": usage}})


class Fetcher:
    """A fetch fake that counts calls and replays results (a dict) or raises (an exception)."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0

    def __call__(self, token):
        self.calls += 1
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(result, Exception):
            raise result
        return result


class UsageRefreshTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache = Path(self._tmp.name) / "usage.json"

    def get(self, now, fetch, interval=300):
        return pu.get_usage(now, self.cache, interval, read=lambda: "fake-token", fetch=fetch)

    def test_within_interval_serves_the_cache_without_fetching(self):
        self.get(NOW, Fetcher(SAMPLE))
        again = Fetcher(NEWER)
        view = self.get(NOW + timedelta(seconds=299), again)
        self.assertEqual(again.calls, 0)
        self.assertEqual(view.windows[0].used, 40.0)
        self.assertIsNone(view.warning)

    def test_after_the_interval_it_fetches_again_and_updates(self):
        self.get(NOW, Fetcher(SAMPLE))
        again = Fetcher(NEWER)
        view = self.get(NOW + timedelta(seconds=301), again)
        self.assertEqual(again.calls, 1)
        self.assertEqual(view.windows[0].used, 41.0)

    def test_rate_limit_warns_with_last_good_numbers_and_blocks_refetch(self):
        self.get(NOW, Fetcher(SAMPLE))
        later = NOW + timedelta(seconds=400)
        view = self.get(later, Fetcher(pu.RateLimited(None)))
        self.assertTrue(view.warning and view.warning.startswith("WARNING"))
        self.assertEqual(view.windows[0].used, 40.0)
        blocked = Fetcher(NEWER)
        view = self.get(later + timedelta(seconds=10), blocked)
        self.assertEqual(blocked.calls, 0)
        self.assertTrue(view.warning)
        self.assertEqual(view.windows[0].used, 40.0)

    def test_retry_after_is_honoured_at_least(self):
        self.get(NOW, Fetcher(SAMPLE))
        later = NOW + timedelta(seconds=400)
        self.get(later, Fetcher(pu.RateLimited(1800)))  # far longer than the 300s interval
        blocked = Fetcher(NEWER)
        self.get(later + timedelta(seconds=1799), blocked)
        self.assertEqual(blocked.calls, 0)

    def test_fetches_again_once_the_back_off_has_passed(self):
        self.get(NOW, Fetcher(SAMPLE))
        later = NOW + timedelta(seconds=400)
        self.get(later, Fetcher(pu.RateLimited(60)))
        recovered = Fetcher(NEWER)
        view = self.get(later + timedelta(days=1), recovered)  # long past any plausible back-off
        self.assertEqual(recovered.calls, 1)
        self.assertEqual(view.windows[0].used, 41.0)
        self.assertIsNone(view.warning)


class TranscriptRefreshTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        folder = self.home / "-Users-x-proj"
        folder.mkdir()
        self.path = folder / "sess-1.jsonl"

    def collect(self):
        roots = cw.build_tree(self.home, datetime.now(UTC), 7200, datetime.now(UTC).timestamp())
        self.assertEqual(len(roots), 1)
        return roots[0].row

    def test_an_appended_turn_moves_the_anchor(self):
        first = NOW - timedelta(minutes=30)
        self.path.write_text(turn(first) + "\n", encoding="utf-8")
        before = self.collect().state
        newer = NOW - timedelta(minutes=2)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(turn(newer) + "\n")
        after = self.collect().state
        self.assertEqual(cw.parse_ts(before.anchor), first)
        self.assertEqual(cw.parse_ts(after.anchor), newer)
        self.assertGreater(after.remaining_seconds, before.remaining_seconds)

    def test_a_rewritten_shorter_file_is_picked_up(self):
        old, mid, newest = (NOW - timedelta(minutes=m) for m in (30, 20, 10))
        self.path.write_text("\n".join(turn(t) for t in (old, mid, newest)) + "\n", encoding="utf-8")
        self.assertEqual(cw.parse_ts(self.collect().state.anchor), newest)
        # Truncated and rewritten with an earlier last turn (e.g. a compaction): the old content must not linger.
        self.path.write_text(turn(old) + "\n", encoding="utf-8")
        self.assertEqual(cw.parse_ts(self.collect().state.anchor), old)


class PipedWatchTests(unittest.TestCase):
    def test_each_cycle_prints_a_fresh_frame_that_sees_new_turns(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            folder = home / "-Users-x-proj"
            folder.mkdir()
            path = folder / "sess-1.jsonl"
            first = datetime.now(UTC) - timedelta(minutes=30)
            path.write_text(turn(first) + "\n", encoding="utf-8")
            sleeps = []

            def fake_sleep(seconds):
                sleeps.append(seconds)
                if len(sleeps) == 1:  # between frame 1 and 2 a new turn lands
                    with path.open("a", encoding="utf-8") as handle:
                        handle.write(turn(datetime.now(UTC) - timedelta(minutes=1)) + "\n")
                if len(sleeps) >= 2:
                    raise KeyboardInterrupt

            out = io.StringIO()  # not a tty, so the plain piped loop runs
            argv = ["--watch", "5", "--json", "--no-usage", "--no-auth", "--no-alerts", "--projects", str(home)]
            with mock.patch.object(cw.time, "sleep", fake_sleep), contextlib.redirect_stdout(out):
                code = cw.main(argv)
            self.assertEqual(code, 0)
            self.assertEqual(sleeps, [5, 5])
            frames = [json.loads(part) for part in out.getvalue().strip().split("\n\n")]
            self.assertEqual(len(frames), 2)
            anchors = [f["sessions"][0]["state"]["anchor"] for f in frames]
            self.assertLess(cw.parse_ts(anchors[0]), cw.parse_ts(anchors[1]))


if __name__ == "__main__":
    unittest.main()
