"""Colour thresholds and indented subagent titles for claude-watch. No network."""

from __future__ import annotations

import re
import unittest
from datetime import UTC, datetime

from claude_watch import cli as cw

T0 = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)


def state(remaining: int) -> cw.CacheState:
    return cw.CacheState(T0.isoformat(), 3600, "1h", "e", remaining, remaining > 0, 0)


class ColourTests(unittest.TestCase):
    def test_thresholds(self):
        self.assertEqual(cw._colour_for(state(9 * 60)), cw.RED)
        self.assertEqual(cw._colour_for(state(10 * 60)), cw.ORANGE)
        self.assertEqual(cw._colour_for(state(29 * 60)), cw.ORANGE)
        self.assertEqual(cw._colour_for(state(30 * 60)), cw.GREEN)
        self.assertEqual(cw._colour_for(state(59 * 60)), cw.GREEN)

    def test_expired_is_grey_and_no_state_is_uncoloured(self):
        self.assertEqual(cw._colour_for(state(-1)), cw.GREY)
        self.assertIsNone(cw._colour_for(None))

    def test_paint_wraps_and_resets(self):
        self.assertEqual(cw._paint("x", cw.RED), f"{cw.RED}x{cw.RESET}")
        self.assertEqual(cw._paint("x", None), "x")

    def test_default_render_has_no_escape_codes(self):
        row = cw.SessionRow("aaaaaaaa-1", "demo", "Title", "/x", state(5 * 60))
        self.assertNotIn("\x1b[", cw.render_tree([cw.TreeNode(row)], T0))

    def test_colour_render_paints_time_and_session(self):
        row = cw.SessionRow("aaaaaaaa-1", "demo", "Title", "/x", state(5 * 60))
        text = cw.render_tree([cw.TreeNode(row)], T0, colour=True)
        self.assertIn(f"{cw.RED} 5m 00s", text)
        self.assertIn(f"{cw.RED}aaaaaaaa", text)

    def test_padding_is_applied_before_colour(self):
        row = cw.SessionRow("aaaaaaaa-1", "demo", "Title", "/x", state(5 * 60))
        line = cw.render_tree([cw.TreeNode(row)], T0, colour=True).splitlines()[3]
        self.assertIn(f"{cw.RED}{' 5m 00s':<{cw.COL_TIME}}{cw.RESET}", line)
        self.assertIn(f"{cw.RED}{'aaaaaaaa':<{cw.COL_SESSION}}{cw.RESET}", line)

    def test_state_pill_is_a_chip_on_the_row_colour(self):
        warm = cw._pill(state(5 * 60), True)
        self.assertIn(cw.RED.replace("[38;", "[48;"), warm)
        self.assertIn(" WARM ", warm)
        self.assertIn(cw.DARK, warm)
        cold = cw._pill(state(-5), True)
        self.assertIn(cw.PILL_COLD_BG + cw.GREY + " COLD ", cold)
        self.assertEqual(cw._pill(state(5 * 60), False), "WARM    ")
        self.assertEqual(cw._pill(state(-5), False), "COLD    ")


class SubagentTitleTests(unittest.TestCase):
    def test_subagent_hangs_off_its_parent_in_the_project_column(self):
        parent = cw.TreeNode(cw.SessionRow("aaaaaaaa-1", "demo", "Parent", "/x", state(3000)))
        child_row = cw.SessionRow("bbbbbbbb-2", "demo", "Check", "/y", state(3000), "aaaaaaaa-1", "gp", False)
        parent.children = [cw.TreeNode(child_row)]
        lines = cw.render_tree([parent], T0).splitlines()
        parent_line, child_line = lines[3], lines[4]
        self.assertNotIn("├─", parent_line)
        self.assertRegex(child_line, r"└─\s+bbbbbbbb\s+gp: Check \[done\]")

    def test_last_child_closes_the_branch(self):
        parent = cw.TreeNode(cw.SessionRow("aaaaaaaa-1", "demo", "Parent", "/x", state(3000)))
        parent.children = [
            cw.TreeNode(cw.SessionRow(f"child{n}xx", "demo", "C", "/y", state(3000), "aaaaaaaa-1", "gp", False))
            for n in range(3)
        ]
        lines = cw.render_tree([parent], T0).splitlines()
        glyphs = [re.search("[├└]─", line).group() for line in lines[4:7]]
        self.assertEqual(glyphs, ["├─", "├─", "└─"])

    def test_coloured_branch_glyph_is_grey(self):
        parent = cw.TreeNode(cw.SessionRow("aaaaaaaa-1", "demo", "Parent", "/x", state(3000)))
        parent.children = [cw.TreeNode(cw.SessionRow("bbbbbbbb-2", "demo", "C", "/y", state(3000), "aaaaaaaa-1"))]
        self.assertIn(f"{cw.GREY}└─{cw.RESET}", cw.render_tree([parent], T0, colour=True))


if __name__ == "__main__":
    unittest.main()
