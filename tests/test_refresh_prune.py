"""Next-refresh countdown and hiding cold rows expired over an hour. Offline."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from claude_watch import cli as cw
from claude_watch import usage as pu

NOW = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)


def usage_view(fetched_at, now_offset_s: int = 0):
    windows = (pu.Window("Session", 50, None), pu.Window("Week", 7, None))
    return pu.UsageView(windows, fetched_at)


class UsageNoteTests(unittest.TestCase):
    def test_fetched_and_next_wall_clock_times(self):
        fetched = NOW - timedelta(seconds=60)
        text = cw._usage_note(usage_view(fetched), NOW, 300)
        clock = lambda moment: moment.astimezone().strftime("%H:%M")  # noqa: E731
        self.assertEqual(text, f"fetched {clock(fetched)} · next {clock(fetched + timedelta(seconds=300))} (4m 00s)")

    def test_backoff_retry_time_replaces_the_interval(self):
        fetched = NOW - timedelta(seconds=600)
        view = pu.UsageView(usage_view(fetched).windows, fetched, "WARNING: x", retry_at=NOW + timedelta(seconds=1200))
        text = cw._usage_note(view, NOW, 300)
        self.assertTrue(text.endswith("(20m 00s)"), text)
        self.assertIn("· retry ", text)

    def test_backoff_before_any_fetch(self):
        view = pu.UsageView((), None, "WARNING: x", retry_at=NOW + timedelta(seconds=90))
        self.assertEqual(cw._usage_note(view, NOW, 300).split(" · ")[0], "not fetched yet")
        self.assertTrue(cw._usage_note(view, NOW, 300).endswith("(1m 30s)"))

    def test_due_now_when_overdue(self):
        text = cw._usage_note(usage_view(NOW - timedelta(seconds=400)), NOW, 300)
        self.assertTrue(text.endswith("refresh due now"))

    def test_box_title_carries_the_note(self):
        header = cw.render_usage(usage_view(NOW), NOW, 300)[0]
        self.assertIn("Plan usage", header)
        self.assertIn("fetched", header)


def row(name: str, remaining: int, children=()):
    state = cw.CacheState(NOW.isoformat(), 3600, "1h", "e", remaining, remaining > 0, 0)
    return cw.TreeNode(cw.SessionRow(name, "p", name, "/x", state), list(children))


class PruneTests(unittest.TestCase):
    def test_cold_over_an_hour_is_hidden(self):
        kept = cw._prune_stale([row("old", -3601), row("recent", -3599), row("warm", 60)])
        self.assertEqual([n.row.session_id for n in kept], ["recent", "warm"])

    def test_stale_subagent_removed_from_a_visible_parent(self):
        parent = row("parent", 600, children=[row("stale-child", -7200), row("fresh-child", -10)])
        kept = cw._prune_stale([parent])
        self.assertEqual([c.row.session_id for c in kept[0].children], ["fresh-child"])

    def test_stale_parent_stays_while_a_child_is_shown(self):
        parent = row("stale-parent", -9000, children=[row("live", 900)])
        kept = cw._prune_stale([parent])
        self.assertEqual([n.row.session_id for n in kept], ["stale-parent"])

    def test_stale_parent_with_only_stale_children_is_hidden(self):
        parent = row("stale-parent", -9000, children=[row("old-child", -8000)])
        self.assertEqual(cw._prune_stale([parent]), [])


if __name__ == "__main__":
    unittest.main()
