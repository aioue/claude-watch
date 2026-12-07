"""Every time value ticks from its stored expiry, without reading transcripts. Offline."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from claude_watch import cli as cw

NOW = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)


def row(name: str, expires_in: int):
    expires = NOW + timedelta(seconds=expires_in)
    state = cw.CacheState(NOW.isoformat(), 3600, "1h", expires.isoformat(), expires_in, expires_in > 0, 500)
    return cw.TreeNode(cw.SessionRow(name, "p", name, "/x", state))


class TickTests(unittest.TestCase):
    def test_remaining_counts_down_from_expiry(self):
        roots = [row("a", 600)]
        later = NOW + timedelta(seconds=37)
        ticked = cw._retick_roots(roots, later)
        self.assertEqual(ticked[0].row.state.remaining_seconds, 563)
        self.assertTrue(ticked[0].row.state.warm)

    def test_warm_turns_cold_at_expiry(self):
        ticked = cw._retick_roots([row("a", 5)], NOW + timedelta(seconds=6))
        self.assertFalse(ticked[0].row.state.warm)
        self.assertEqual(ticked[0].row.state.remaining_seconds, -1)

    def test_original_rows_are_not_mutated(self):
        roots = [row("a", 600)]
        cw._retick_roots(roots, NOW + timedelta(seconds=100))
        self.assertEqual(roots[0].row.state.remaining_seconds, 600)

    def test_children_tick_too(self):
        parent = row("p", 900)
        parent.children = [row("c", 120)]
        ticked = cw._retick_roots([parent], NOW + timedelta(seconds=30))
        self.assertEqual(ticked[0].children[0].row.state.remaining_seconds, 90)


if __name__ == "__main__":
    unittest.main()
