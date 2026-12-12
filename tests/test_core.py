"""Pure-function tests for claude-watch. No network, no real transcripts."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from claude_watch import cli as cw

T0 = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)


def assistant(at: datetime, *, one_h: int = 0, five_m: int = 0, read: int = 0) -> str:
    usage = {
        "input_tokens": 2,
        "cache_creation_input_tokens": one_h + five_m,
        "cache_read_input_tokens": read,
        "output_tokens": 10,
        "cache_creation": {"ephemeral_1h_input_tokens": one_h, "ephemeral_5m_input_tokens": five_m},
    }
    record = {"type": "assistant", "timestamp": at.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "message": {"usage": usage}}
    return json.dumps(record)


def scan_of(lines: list[str]) -> cw._Scan:
    scan = cw._Scan()
    for line in lines:
        cw._ingest(scan, line.encode())
    return scan


def state_from(lines: list[str], now: datetime):
    return cw._state_from_usage(scan_of(lines).usage_records, now)


class ComputeStateTests(unittest.TestCase):
    def test_no_records_returns_none(self):
        self.assertIsNone(state_from(["", '{"type":"user"}'], T0))

    def test_partial_last_line_is_ignored(self):
        lines = [assistant(T0, one_h=100), '{"type":"assistant","timest']
        state = state_from(lines, T0 + timedelta(minutes=1))
        self.assertIsNotNone(state)
        self.assertEqual(state.ttl_source, "1h")

    def test_one_hour_cache_warm_with_time_left(self):
        state = state_from([assistant(T0, one_h=500)], T0 + timedelta(minutes=10))
        self.assertTrue(state.warm)
        self.assertEqual(state.ttl_seconds, 3600)
        self.assertEqual(state.remaining_seconds, 3600 - 600)

    def test_five_minute_cache_goes_cold(self):
        state = state_from([assistant(T0, five_m=500)], T0 + timedelta(minutes=6))
        self.assertFalse(state.warm)
        self.assertEqual(state.ttl_seconds, 300)
        self.assertLess(state.remaining_seconds, 0)

    def test_ttl_is_taken_from_last_cache_write_not_last_turn(self):
        # Last turn only read from cache, so its TTL must come from the earlier 1h write.
        lines = [assistant(T0, one_h=500), assistant(T0 + timedelta(minutes=2), read=500)]
        state = state_from(lines, T0 + timedelta(minutes=3))
        self.assertEqual(state.ttl_source, "1h")
        self.assertEqual(state.anchor, (T0 + timedelta(minutes=2)).isoformat())

    def test_missing_bucket_falls_back_to_flat_field(self):
        record = {
            "type": "assistant",
            "timestamp": "2026-11-22T12:00:00.000Z",
            "message": {"usage": {"cache_creation_input_tokens": 40}},
        }
        state = state_from([json.dumps(record)], T0)
        self.assertEqual(state.ttl_seconds, 300)
        self.assertIn("unknown", state.ttl_source)

    def test_recache_tokens_is_read_plus_write_of_last_turn(self):
        state = state_from([assistant(T0, one_h=30, read=1000)], T0 + timedelta(hours=2))
        self.assertFalse(state.warm)
        self.assertEqual(state.recache_tokens, 1030)

    def test_bad_timestamp_is_skipped(self):
        bad = json.dumps({"type": "assistant", "timestamp": "not-a-time", "message": {"usage": {}}})
        self.assertIsNone(state_from([bad], T0))


class RowTests(unittest.TestCase):
    def test_title_takes_latest(self):
        lines = [
            json.dumps({"type": "custom-title", "customTitle": "Old name"}),
            json.dumps({"type": "custom-title", "customTitle": "New name"}),
        ]
        self.assertEqual(scan_of(lines).title, "New name")
        self.assertEqual(scan_of([]).title, "")

    def test_project_label(self):
        home = Path("/home/me")
        self.assertEqual(cw.project_label("-home-me-src-github-demo", home), "demo")
        self.assertEqual(cw.project_label("-home-me", home), "~")
        self.assertEqual(
            cw.project_label("-home-me-src-github-translator-rs-scripts-opus-trainer", home),
            "translator-rs-scripts-opus-trainer",
        )

    def test_project_label_tries_each_source_root_then_home(self):
        home = Path("/home/me")
        self.assertEqual(cw.project_label("-home-me-src-tool", home), "tool")
        self.assertEqual(cw.project_label("-home-me-code-tool", home), "tool")
        self.assertEqual(cw.project_label("-home-me-projects-tool", home), "tool")
        self.assertEqual(cw.project_label("-home-me-Documents-tool", home), "Documents-tool")

    def test_project_label_follows_the_real_home_with_dots_and_slashes(self):
        # Claude turns "/" and "." into "-", so /home/jo.smith becomes -home-jo-smith.
        home = Path("/home/jo.smith")
        self.assertEqual(cw.project_label("-home-jo-smith-src-github-app", home), "app")
        self.assertEqual(cw.project_label("-home-jo-smith", home), "~")
        with mock.patch.object(cw.Path, "home", return_value=home):
            self.assertEqual(cw.project_label("-home-jo-smith-code-app"), "app")

    def test_project_label_of_a_foreign_folder_just_drops_the_leading_dash(self):
        self.assertEqual(cw.project_label("-mnt-data-thing", Path("/home/me")), "mnt-data-thing")

    def test_sort_puts_warm_soonest_first_then_cold(self):
        def row(name, remaining):
            warm = remaining > 0
            state = cw.CacheState("a", 3600, "1h", "e", remaining, warm, 0)
            return cw.SessionRow(name, "p", "", "/x", state)

        rows = [row("cold-old", -7200), row("warm-long", 3000), row("cold-recent", -60), row("warm-short", 120)]
        ordered = [r.session_id for r in sorted(rows, key=cw._sort_key)]
        self.assertEqual(ordered, ["warm-short", "warm-long", "cold-recent", "cold-old"])


class FileTests(unittest.TestCase):
    def test_recent_transcripts_filters_by_mtime_and_sorts_newest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "proj-a").mkdir()
            (base / "proj-b").mkdir()
            old = base / "proj-a" / "old.jsonl"
            mid = base / "proj-b" / "mid.jsonl"
            new = base / "proj-b" / "new.jsonl"
            for p in (old, mid, new):
                p.write_text("{}\n")
            now = 10_000_000
            os.utime(old, (now - 99_999, now - 99_999))
            os.utime(mid, (now - 600, now - 600))
            os.utime(new, (now - 60, now - 60))
            found = cw.recent_transcripts(base, within_seconds=3600, now_ts=now)
            self.assertEqual(found, [new, mid])

    def test_recent_transcripts_missing_folder(self):
        self.assertEqual(cw.recent_transcripts(Path("/nonexistent-claude-watch-test"), 3600, 0), [])

    def test_load_row_skips_session_without_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "abc.jsonl"
            path.write_text('{"type":"user"}\n')
            self.assertIsNone(cw.load_row(path, T0))


def _write_transcript(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


class TreeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.projects = Path(self._tmp.name) / "projects"
        self.proj = self.projects / "-home-me-src-github-demo"
        self.parent_id = "056121a1-0000-0000-0000-000000000000"
        # Files are written now, so the window must be measured from the real clock.
        # T0 is only used as the fixed "now" for cache arithmetic.
        self.now_ts = datetime.now(UTC).timestamp()

    def tearDown(self):
        self._tmp.cleanup()

    def _parent(self, at: datetime, title: str = "Parent work") -> None:
        _write_transcript(
            self.proj / f"{self.parent_id}.jsonl",
            [json.dumps({"type": "custom-title", "customTitle": title}), assistant(at, one_h=100)],
        )

    def _subagent(self, agent: str, at: datetime, meta: dict | None) -> Path:
        path = self.proj / self.parent_id / "subagents" / f"agent-{agent}.jsonl"
        _write_transcript(path, [assistant(at, read=500)])
        if meta is not None:
            path.with_name(f"agent-{agent}.meta.json").write_text(json.dumps(meta))
        return path

    def test_subagents_nest_under_parent_with_meta(self):
        self._parent(T0)
        self._subagent(
            "aaa111",
            T0 + timedelta(minutes=5),
            {"agentType": "general-purpose", "description": "Verify claims", "finished": False},
        )
        roots = cw.build_tree(self.projects, T0, 3600, self.now_ts)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0].row.session_id, self.parent_id)
        self.assertEqual(len(roots[0].children), 1)
        child = roots[0].children[0].row
        self.assertEqual(child.session_id, "aaa111")
        self.assertEqual(child.parent_id, self.parent_id)
        self.assertEqual(child.agent_type, "general-purpose")
        self.assertIs(child.running, True)

    def test_subagent_without_meta_still_nests(self):
        self._parent(T0)
        self._subagent("bbb222", T0, None)
        roots = cw.build_tree(self.projects, T0, 3600, self.now_ts)
        self.assertEqual(roots[0].children[0].row.session_id, "bbb222")
        self.assertIsNone(roots[0].children[0].row.running)

    def test_orphan_subagent_is_its_own_root(self):
        # Parent transcript never written: the subagent still shows, as a root.
        self._subagent("ccc333", T0, {"agentType": "x", "description": "d", "finished": True})
        roots = cw.build_tree(self.projects, T0, 3600, self.now_ts)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0].row.session_id, "ccc333")
        self.assertIs(roots[0].row.running, False)

    def test_children_sorted_warm_first(self):
        self._parent(T0)
        self._subagent("old", T0 - timedelta(minutes=50), None)  # cold soon / expires sooner
        self._subagent("new", T0 + timedelta(minutes=1), None)
        roots = cw.build_tree(self.projects, T0 + timedelta(minutes=2), 3600 * 3, self.now_ts + 120)
        self.assertEqual([c.row.session_id for c in roots[0].children], ["new", "old"])

    def test_json_nests_subagents(self):
        self._parent(T0)
        self._subagent("ddd444", T0, {"agentType": "t", "description": "d", "finished": True})
        data = cw.node_to_dict(cw.build_tree(self.projects, T0, 3600, self.now_ts)[0])
        self.assertEqual(data["subagents"][0]["session_id"], "ddd444")


class RenderTests(unittest.TestCase):
    def test_tree_shows_time_left_cold_recache_and_branches(self):
        warm = cw.CacheState(T0.isoformat(), 3600, "1h", "e", 3450, True, 0)
        cold = cw.CacheState(T0.isoformat(), 300, "5m", "e", -1200, False, 905)
        parent = cw.TreeNode(cw.SessionRow("aaaaaaaa-1", "demo", "Desktop cache mods", "/x", warm))
        child_a = cw.TreeNode(cw.SessionRow("a1", "demo", "Check", "/y", cold, "aaaaaaaa-1", "gp", True))
        child_b = cw.TreeNode(cw.SessionRow("b2", "demo", "Other", "/z", warm, "aaaaaaaa-1", "gp", False))
        parent.children = [child_a, child_b]
        text = cw.render_tree([parent], T0)
        self.assertIn("57m", text)
        self.assertNotIn("left", text.split("TIME = ")[0])  # the word lives only in the legend
        self.assertIn("-20m", text)
        self.assertIn("905", text)
        self.assertIn("Desktop cache mods", text)
        self.assertRegex(text, r"├─\s+a1")
        self.assertRegex(text, r"└─\s+b2")  # the last child closes the branch
        self.assertIn("gp: Check [running]", text)
        self.assertIn("gp: Other [done]", text)

    def test_empty_tree(self):
        text = cw.render_tree([], T0)
        self.assertIn("No sessions", text)
        self.assertTrue(text.startswith("+- Prompt cache"))  # inside the box

    def test_long_title_is_truncated(self):
        self.assertTrue(cw.truncate("x" * 100, 40).endswith("…"))
        self.assertEqual(cw.visible_width(cw.truncate("x" * 100, 40)), 40)


class DurationTests(unittest.TestCase):
    def test_format_duration(self):
        self.assertEqual(cw.format_duration(45), "45s")
        self.assertEqual(cw.format_duration(125), "2m")
        self.assertEqual(cw.format_duration(59), "59s")
        self.assertEqual(cw.format_duration(60), "1m")
        self.assertEqual(cw.format_duration(-125), "2m")
        self.assertEqual(cw.format_duration(3725), "1h 02m")

    def test_format_duration_exact_keeps_seconds(self):
        self.assertEqual(cw.format_duration(125, exact=True), "2m 05s")
        self.assertEqual(cw.format_duration(45, exact=True), "45s")
        self.assertEqual(cw.format_duration(3725, exact=True), "1h 02m")


if __name__ == "__main__":
    unittest.main()
