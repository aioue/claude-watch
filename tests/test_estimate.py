"""Tests for the re-cache percent estimate. Temp transcript files only, no network."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from claude_watch import estimate as est

NOW = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)
RESETS = NOW + timedelta(hours=1)  # window = 01:00 .. 06:00


def line(
    at: datetime, usage: dict, msg_id: str = "m1", model: str = "claude-sonnet-5-5", req: str | None = None
) -> str:
    rec = {
        "type": "assistant",
        "timestamp": at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "message": {"id": msg_id, "model": model, "usage": usage},
    }
    if req:
        rec["requestId"] = req
    return json.dumps(rec)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        est._FILE_CACHE.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "projects"
        (self.home / "proj").mkdir(parents=True)

    def write(self, name: str, lines: list[str]) -> Path:
        path = self.home / "proj" / name
        path.write_text("\n".join(lines) + "\n")
        return path


class TurnCost(unittest.TestCase):
    # Sonnet 5.5: $2 in, $10 out per MTok.
    def cost(self, usage: dict, model: str = "claude-sonnet-5-5") -> float:
        return est.turn_cost(usage, model) * 1_000_000

    def test_buckets(self) -> None:
        self.assertAlmostEqual(self.cost({"input_tokens": 1000}), 2000)
        self.assertAlmostEqual(
            self.cost({"cache_read_input_tokens": 1000}), 100
        )  # 0.05x input: the published 5.x read price
        self.assertAlmostEqual(self.cost({"output_tokens": 1000}), 10000)
        self.assertAlmostEqual(self.cost({"cache_creation_input_tokens": 1000}), 2500)  # no split: 5m
        self.assertAlmostEqual(self.cost({"cache_creation": {"ephemeral_5m_input_tokens": 1000}}), 2500)
        self.assertAlmostEqual(self.cost({"cache_creation": {"ephemeral_1h_input_tokens": 1000}}), 4000)

    def test_model_weight(self) -> None:
        usage = {"input_tokens": 1000}
        self.assertAlmostEqual(self.cost(usage, "claude-opus-5-5"), 4000)
        self.assertAlmostEqual(self.cost(usage, "claude-haiku-5-5"), 100)

    def test_unknown_model_uses_sonnet(self) -> None:
        self.assertAlmostEqual(self.cost({"input_tokens": 1000}, "claude-new-9"), 2000)
        self.assertAlmostEqual(self.cost({"input_tokens": 1000}, None), 2000)


class Calibrate(Base):
    BIG = {"input_tokens": 1_000_000}  # $2 on Sonnet

    def test_dedupe_streamed_records_keep_last(self) -> None:
        at = NOW - timedelta(hours=1)
        self.write("a.jsonl", [line(at, {"output_tokens": 1}), line(at, self.BIG)])
        cal = est.calibrate([self.home], 10, RESETS, NOW)
        self.assertEqual(cal.turns, 1)
        self.assertAlmostEqual(cal.window_cost, 2.0)
        self.assertAlmostEqual(cal.cost_per_percent, 0.2)

    def test_request_id_distinguishes(self) -> None:
        at = NOW - timedelta(hours=1)
        self.write("a.jsonl", [line(at, self.BIG, req="r1"), line(at, self.BIG, req="r2")])
        self.assertEqual(est.calibrate([self.home], 10, RESETS, NOW).turns, 2)

    def test_symlinked_home_counted_once(self) -> None:
        self.write("a.jsonl", [line(NOW - timedelta(hours=1), self.BIG)])
        link = Path(self.tmp.name) / "link"
        link.symlink_to(self.home, target_is_directory=True)
        cal = est.calibrate([self.home, link], 10, RESETS, NOW)
        self.assertEqual(cal.turns, 1)

    def test_file_linked_into_two_places_counted_once(self) -> None:
        real = self.write("a.jsonl", [line(NOW - timedelta(hours=1), self.BIG)])
        (self.home / "proj" / "b.jsonl").symlink_to(real)  # a symlinked file
        (self.home / "proj" / "c.jsonl").hardlink_to(real)  # a second name for the same inode
        other = Path(self.tmp.name) / "other" / "proj"
        other.mkdir(parents=True)
        (other / "a.jsonl").symlink_to(real)  # the same file reached through a second home
        found = est._transcripts([self.home, other.parent], NOW - timedelta(hours=5))
        self.assertEqual(len(found), 1)
        self.assertEqual(est.calibrate([self.home, other.parent], 10, RESETS, NOW).turns, 1)

    def test_distinct_files_with_the_same_name_are_both_kept(self) -> None:
        self.write("a.jsonl", [line(NOW - timedelta(hours=1), self.BIG, "m1")])
        other = Path(self.tmp.name) / "other" / "proj"
        other.mkdir(parents=True)
        (other / "a.jsonl").write_text(line(NOW - timedelta(hours=1), self.BIG, "m2") + "\n")
        self.assertEqual(len(est._transcripts([self.home, other.parent], NOW - timedelta(hours=5))), 2)

    def test_old_files_are_dropped_by_mtime_before_anything_else(self) -> None:
        old = self.write("old.jsonl", [line(NOW - timedelta(hours=1), self.BIG)])
        new = self.write("new.jsonl", [line(NOW - timedelta(hours=1), self.BIG, "m2")])
        cutoff = NOW - timedelta(hours=5)
        os.utime(old, (cutoff.timestamp() - 60, cutoff.timestamp() - 60))
        found = est._transcripts([self.home], cutoff)
        self.assertEqual([p.name for p in found], [new.name])

    def test_no_per_file_path_resolution(self) -> None:
        for n in range(5):
            self.write(f"s{n}.jsonl", [line(NOW - timedelta(hours=1), self.BIG, f"m{n}")])
        with mock.patch.object(Path, "resolve", autospec=True, side_effect=Path.resolve) as resolve:
            found = est._transcripts([self.home], NOW - timedelta(hours=5))
        self.assertEqual(len(found), 5)
        self.assertEqual(resolve.call_count, 1)  # the home, once; never each file

    def test_subagent_files_included(self) -> None:
        sub = self.home / "proj" / "sess" / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-1.jsonl").write_text(line(NOW - timedelta(hours=1), self.BIG) + "\n")
        self.assertEqual(est.calibrate([self.home], 10, RESETS, NOW).turns, 1)

    def test_outside_window_ignored(self) -> None:
        self.write(
            "a.jsonl",
            [
                line(NOW - timedelta(hours=5), self.BIG, "old"),  # before 01:00
                line(NOW + timedelta(minutes=5), self.BIG, "future"),
                line(NOW - timedelta(hours=1), self.BIG, "in"),
            ],
        )
        self.assertEqual(est.calibrate([self.home], 10, RESETS, NOW).turns, 1)

    def test_none_when_used_low_or_missing(self) -> None:
        self.write("a.jsonl", [line(NOW - timedelta(hours=1), self.BIG)])
        self.assertIsNone(est.calibrate([self.home], 1.9, RESETS, NOW))
        self.assertIsNone(est.calibrate([self.home], None, RESETS, NOW))
        self.assertIsNone(est.calibrate([self.home], 10, None, NOW))

    def test_none_when_cost_tiny(self) -> None:
        self.write("a.jsonl", [line(NOW - timedelta(hours=1), {"input_tokens": 10})])
        self.assertIsNone(est.calibrate([self.home], 10, RESETS, NOW))

    def test_unknown_model_flagged(self) -> None:
        self.write("a.jsonl", [line(NOW - timedelta(hours=1), self.BIG, model="claude-new-9")])
        cal = est.calibrate([self.home], 10, RESETS, NOW)
        self.assertEqual(cal.unknown_models, ("claude-new-9",))
        self.assertAlmostEqual(cal.window_cost, 2.0)

    def test_cache_reused_when_unchanged(self) -> None:
        path = self.write("a.jsonl", [line(NOW - timedelta(hours=1), self.BIG)])
        calls = []
        real = est._add_line
        est._add_line = lambda p, by_key, text: (calls.append(text), real(p, by_key, text))[1]
        self.addCleanup(setattr, est, "_add_line", real)
        est.calibrate([self.home], 10, RESETS, NOW)
        est.calibrate([self.home], 10, RESETS, NOW)
        self.assertEqual(len(calls), 1)
        with path.open("a") as handle:
            handle.write(line(NOW - timedelta(minutes=30), self.BIG, "m2") + "\n")
        self.assertEqual(est.calibrate([self.home], 10, RESETS, NOW).turns, 2)
        self.assertEqual(len(calls), 2)  # only the appended line was parsed

    def test_unfinished_last_line_counts_once_and_is_not_duplicated(self) -> None:
        path = self.write("a.jsonl", [line(NOW - timedelta(hours=1), self.BIG)])
        second = line(NOW - timedelta(minutes=30), self.BIG, "m2")
        with path.open("a") as handle:
            handle.write(second[:30])  # cut mid-record
        self.assertEqual(est.calibrate([self.home], 10, RESETS, NOW).turns, 1)
        with path.open("a") as handle:
            handle.write(second[30:])  # complete JSON, still no newline
        self.assertEqual(est.calibrate([self.home], 10, RESETS, NOW).turns, 2)
        with path.open("a") as handle:
            handle.write("\n")
        self.assertEqual(est.calibrate([self.home], 10, RESETS, NOW).turns, 2)

    def test_rewritten_file_is_read_again(self) -> None:
        path = self.write(
            "a.jsonl", [line(NOW - timedelta(hours=1), self.BIG), line(NOW - timedelta(minutes=50), self.BIG, "m2")]
        )
        self.assertEqual(est.calibrate([self.home], 10, RESETS, NOW).turns, 2)
        path.write_text(line(NOW - timedelta(hours=2), self.BIG, "m3") + "\n")  # shorter: truncated and replaced
        self.assertEqual(est.calibrate([self.home], 10, RESETS, NOW).turns, 1)


class Recache(unittest.TestCase):
    CAL = est.Calibration(cost_per_percent=0.2, window_cost=2.0, used_percent=10, turns=1, unknown_models=())

    def test_arithmetic(self) -> None:
        # 100k tokens, 1h write (2x), Opus 5.5 $4/MTok: 100000*2*4/1e6 = $0.8 -> 4 percent
        self.assertAlmostEqual(est.recache_percent(100_000, 3600, "claude-opus-5-5", self.CAL), 4.0)
        # 5m write (1.25x) on Sonnet $2: 100000*1.25*2/1e6 = 0.25 -> 1.25 percent
        self.assertAlmostEqual(est.recache_percent(100_000, 300, "claude-sonnet-5-5", self.CAL), 1.25)

    def test_none_without_calibration(self) -> None:
        self.assertIsNone(est.recache_percent(100_000, 3600, None, None))

    def test_unknown_model_falls_back(self) -> None:
        self.assertAlmostEqual(est.recache_percent(100_000, 300, "mystery", self.CAL), 1.25)


if __name__ == "__main__":
    unittest.main()
