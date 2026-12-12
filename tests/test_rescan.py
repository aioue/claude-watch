"""A busy session must not force full rescans of every Claude home: the refresh plan, and reusing a scan."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from claude_watch import cli as cw
from claude_watch import estimate

EVERY = 30.0


def plan(**kwargs) -> str | None:
    base = {"last_full": 100.0, "now": 101.0, "every": EVERY, "new_fetch": False, "reload": False, "changed": False}
    return cw.plan_refresh(**{**base, **kwargs})


class PlanRefreshTests(unittest.TestCase):
    def test_first_frame_is_a_full_rescan(self):
        self.assertEqual(plan(last_full=None), "full")

    def test_idle_does_nothing(self):
        self.assertIsNone(plan())

    def test_change_is_a_light_refresh_not_a_rescan(self):
        self.assertEqual(plan(changed=True), "light")

    def test_periodic_rescan_on_the_watch_interval(self):
        self.assertIsNone(plan(now=100 + EVERY - 0.1))
        self.assertEqual(plan(now=100 + EVERY), "full")
        self.assertEqual(plan(now=100 + EVERY, changed=True), "full")

    def test_reload_key_always_rescans(self):
        self.assertEqual(plan(reload=True), "full")

    def test_fresh_usage_rescans_only_after_the_minimum_gap(self):
        self.assertEqual(plan(new_fetch=True, now=100 + cw.MIN_FULL_RESCAN_SECONDS - 1), None)
        self.assertEqual(plan(new_fetch=True, changed=True, now=100 + cw.MIN_FULL_RESCAN_SECONDS - 1), "light")
        self.assertEqual(plan(new_fetch=True, now=100 + cw.MIN_FULL_RESCAN_SECONDS), "full")

    def test_active_session_for_two_minutes_costs_one_rescan_per_interval(self):
        # A transcript changes every 2 s for 120 s; the loop ticks every second, as in the live view.
        last_full, fulls, lights = None, 0, 0
        for second in range(121):
            kind = plan(last_full=last_full, now=float(second), changed=second % 2 == 0)
            if kind == "full":
                last_full, fulls = float(second), fulls + 1
            elif kind == "light":
                lights += 1
        self.assertEqual(fulls, 1 + 120 // int(EVERY))  # at 0, 30, 60, 90, 120
        self.assertGreater(lights, 40)


def record(kind: str, seconds: int) -> str:
    stamp = datetime.fromtimestamp(1_800_000_000 + seconds, UTC).isoformat().replace("+00:00", "Z")
    usage = {"cache_read_input_tokens": 10, "cache_creation_input_tokens": 5}
    message = {"role": "user", "content": "hi"} if kind == "user" else {"usage": usage}
    return json.dumps({"type": kind, "timestamp": stamp, "cwd": "/w", "message": message}) + "\n"


class FoundTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "projects"
        (self.home / "proj").mkdir(parents=True)
        self.now_ts = 1_800_000_100.0
        self.now = datetime.fromtimestamp(self.now_ts, UTC)
        cw._SCANS.clear()

    def session(self, name: str, mtime: float) -> Path:
        path = self.home / "proj" / f"{name}.jsonl"
        path.write_text(record("user", 0) + record("assistant", 5))
        os.utime(path, (mtime, mtime))
        return path

    def build(self, found=None):
        return cw.build_tree([self.home], self.now, 3600, self.now_ts, Path("/nonexistent.db"), found=found)

    def test_discover_matches_the_recent_helpers(self):
        a = self.session("a", self.now_ts - 60)
        b = self.session("b", self.now_ts - 30)
        self.session("old", self.now_ts - 99_999)
        sub = self.home / "proj" / "a" / "subagents" / "agent-1.jsonl"
        sub.parent.mkdir(parents=True)
        sub.write_text(record("user", 0) + record("assistant", 6))
        os.utime(sub, (self.now_ts - 5, self.now_ts - 5))
        found = cw.discover([self.home], 3600, self.now_ts)
        self.assertEqual([p for p, _ in found.top], [b, a])
        self.assertEqual([p for p, _ in found.sub], [sub])
        self.assertEqual([p for p, _ in found.top], cw.recent_transcripts(self.home, 3600, self.now_ts))
        self.assertEqual([p for p, _ in found.sub], cw.recent_subagent_transcripts(self.home, 3600, self.now_ts))

    def test_build_tree_with_found_does_not_scan_the_homes(self):
        path = self.session("a", self.now_ts - 60)
        found = cw.discover([self.home], 3600, self.now_ts)
        with mock.patch.object(estimate, "walk_transcripts", side_effect=AssertionError("scanned")):
            roots = self.build(found)
        self.assertEqual([n.row.path for n in roots], [str(path)])

    def test_known_file_is_refreshed_new_file_waits_for_the_next_full_scan(self):
        path = self.session("a", self.now_ts - 60)
        found = cw.discover([self.home], 3600, self.now_ts)
        self.build(found)
        with path.open("a") as handle:
            handle.write(record("assistant", 9))
        os.utime(path, (self.now_ts - 50, self.now_ts - 50))
        self.session("new", self.now_ts - 10)  # appears after the scan
        light = self.build(found.restat())
        self.assertEqual([n.row.session_id for n in light], ["a"])
        self.assertEqual(len(cw._SCANS[str(path)].usage_records), 2)  # the appended line was read
        full = self.build(cw.discover([self.home], 3600, self.now_ts))
        self.assertEqual({n.row.session_id for n in full}, {"a", "new"})

    def test_restat_reorders_by_the_new_mtime_and_drops_deleted_files(self):
        a = self.session("a", self.now_ts - 60)
        b = self.session("b", self.now_ts - 30)
        c = self.session("c", self.now_ts - 20)
        found = cw.discover([self.home], 3600, self.now_ts)
        self.assertEqual([p.stem for p, _ in found.top], ["c", "b", "a"])
        os.utime(a, (self.now_ts, self.now_ts))
        c.unlink()
        again = found.restat()
        self.assertEqual([p for p, _ in again.top], [a, b])

    def test_the_same_session_in_two_homes_is_counted_once_under_the_newest_copy(self):
        other = Path(self._tmp.name) / "other"
        (other / "proj").mkdir(parents=True)
        self.session("a", self.now_ts - 60)
        twin = other / "proj" / "a.jsonl"
        twin.write_text(record("user", 0) + record("assistant", 5))
        os.utime(twin, (self.now_ts - 10, self.now_ts - 10))
        roots = cw.build_tree([self.home, other], self.now, 3600, self.now_ts, Path("/nonexistent.db"))
        self.assertEqual([n.row.path for n in roots], [str(twin)])

    def test_discovery_stats_each_transcript_once_through_its_directory_entry(self):
        for n in range(6):
            self.session(f"s{n}", self.now_ts - 60 - n)
        with mock.patch("os.stat", side_effect=AssertionError("stat by path")), mock.patch("os.lstat") as lstat:
            found = cw.discover([self.home], 3600, self.now_ts)
        lstat.assert_not_called()  # no per-file path stat or lstat: DirEntry.stat is the only one, kept with the mtime
        self.assertEqual(len(found.top), 6)
        self.assertTrue(all(mtime > 0 for _, mtime in found.top))


if __name__ == "__main__":
    unittest.main()
