"""Fitting the Prompt cache box to a pane height (watch mode on a terminal). Offline, no terminal needed."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

from claude_watch import cli as cw
from claude_watch import usage as pu

T0 = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)
WIDTH = 100
WARM = cw.CacheState(T0.isoformat(), 3600, "1h", "e", 1800, True, 0)


def cold(tokens: int) -> cw.CacheState:
    return cw.CacheState(T0.isoformat(), 300, "5m", "e", -600, False, tokens)


def group(index: int, cold_tokens: list[int], warm_children: int = 0) -> cw.TreeNode:
    parent = cw.TreeNode(cw.SessionRow(f"parent{index:02d}-x", "proj", f"Parent {index}", "/p", WARM))
    for n in range(warm_children):
        parent.children.append(
            cw.TreeNode(cw.SessionRow(f"w{index}{n}", "proj", "warm", "/w", WARM, parent.row.session_id, "gp", True))
        )
    for n, tokens in enumerate(cold_tokens):
        parent.children.append(
            cw.TreeNode(
                cw.SessionRow(f"c{index}{n}", "proj", "cold", "/c", cold(tokens), parent.row.session_id, "gp", False)
            )
        )
    return parent


def lines_of(roots, max_lines=None, colour=False):
    return cw.render_tree(roots, T0, colour, WIDTH, None, max_lines).split("\n")


class FitTests(unittest.TestCase):
    def test_frame_under_budget_is_unchanged(self):
        roots = [group(1, [100, 200]), group(2, [])]
        full = cw.render_tree(roots, T0, False, WIDTH)
        self.assertEqual(cw.render_tree(roots, T0, False, WIDTH, None, len(full.split("\n"))), full)
        self.assertEqual(cw.render_tree(roots, T0, False, WIDTH, None, 500), full)

    def test_collapse_counts_cold_children_and_sums_tokens(self):
        roots = [group(1, [1_000_000, 200_000, 340_000], warm_children=1)]
        full = lines_of(roots)
        out = lines_of(roots, len(full) - 1)  # one line too tall: collapse is enough
        self.assertEqual(len(out), len(full) - 2)  # 3 cold rows became 1
        summary = [x for x in out if "+3 cold" in x]
        self.assertEqual(len(summary), 1)
        self.assertIn("+3 cold  1.5M", summary[0])
        self.assertIn("└─", summary[0])
        self.assertIn("├─", "\n".join(out))  # the warm child keeps its row, the summary is last
        self.assertTrue(any("TIME = left" in x for x in out))  # legend survives while collapse is enough

    def test_short_tokens(self):
        self.assertEqual(cw._short_tokens(1_234_567), "1.2M")
        self.assertEqual(cw._short_tokens(340_000), "340k")
        self.assertEqual(cw._short_tokens(85), "85")

    def test_legend_dropped_before_rows_are_cut(self):
        roots = [group(i, [10, 20]) for i in range(5)]
        collapsed = len(lines_of(roots, 12))
        self.assertLessEqual(collapsed, 12)
        text = "\n".join(lines_of(roots, 5 + 2 + 5 + 1 + 1))  # box fits only without the legend
        self.assertNotIn("TIME = left", text)
        self.assertNotIn("more rows", text)

    def test_cut_leaves_exactly_budget_lines_with_closed_box(self):
        roots = [group(i, [10, 20, 30]) for i in range(10)]
        for budget in (8, 12, 17):
            out = lines_of(roots, budget)
            self.assertEqual(len(out), budget)
            self.assertTrue(out[-1].startswith("+") and out[-1].endswith("+"))
            self.assertIn("more rows (enlarge the pane, or --hours to narrow)", out[-2])
            self.assertIn("… ", out[-2])

    def test_cut_note_counts_the_removed_rows(self):
        roots = [group(i, []) for i in range(10)]  # 10 rows, no children
        out = lines_of(roots, 10)  # top, header, rule, 5 rows, note, bottom
        self.assertIn("… 5 more rows", "\n".join(out))

    def test_smallest_budget_keeps_header_and_note(self):
        roots = [group(i, [1, 2]) for i in range(6)]
        out = lines_of(roots, 6)
        self.assertEqual(len(out), 6)
        self.assertIn("TIME", out[1])
        self.assertIn("more rows", out[-2])

    def test_every_line_has_box_width(self):
        roots = [group(i, [123_456, 7, 8_000_000], warm_children=1) for i in range(8)]
        for colour in (False, True):
            for budget in (None, 60, 30, 14, 9):
                for line in lines_of(roots, budget, colour):
                    if line[0] not in "+|╭│╰":
                        continue  # the legend is not boxed
                    self.assertEqual(cw.visible_width(line), WIDTH, (colour, budget, line))

    def test_title_and_boxes_above_are_not_touched(self):
        # render() budgets only the cache box: whatever sits above it is outside this function.
        roots = [group(i, [1, 2]) for i in range(30)]
        out = lines_of(roots, 7)
        self.assertEqual(len(out), 7)
        self.assertTrue(out[0].startswith("+- Prompt cache"))


if __name__ == "__main__":
    unittest.main()


class FitOrderTests(unittest.TestCase):
    def test_folding_cold_rows_keeps_the_hints_when_that_is_enough(self):
        roots = [group(1, [100] * 6)]
        hints = ("q quit",)
        full = cw.render_tree(roots, T0, False, WIDTH, None, None, hints=hints).split("\n")
        out = cw.render_tree(roots, T0, False, WIDTH, None, len(full) - 1, hints=hints).split("\n")
        self.assertTrue(any("+6 cold" in line for line in out))
        self.assertEqual(out[-1].strip(), "q quit")


class NarrowPaceTests(unittest.TestCase):
    def test_overrun_outranks_the_reset_time_when_narrow(self):
        now = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)
        week = pu.Window("Week", 64, datetime(2026, 12, 10, 8, 0, tzinfo=UTC))
        body = cw.usage_body(pu.UsageView((week,), now), now, False, cw.layout_for(52), 48)
        self.assertIn("hits 100%", body[0])
        self.assertLessEqual(cw.visible_width(body[0]), 48)
