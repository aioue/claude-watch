"""Responsive layout: every breakpoint at an explicit width, with and without colour. Offline."""

from __future__ import annotations

import re
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from claude_watch import auth as ca
from claude_watch import cli as cw
from claude_watch import estimate as est
from claude_watch import usage as pu

NOW = datetime(2026, 12, 7, 5, 0, 0, tzinfo=UTC)
WIDTHS = (45, 70, 90, 120, 160)
ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
CAL = est.Calibration(0.625, 10.0, 40.0, 12, ())


def usage_view() -> pu.UsageView:
    return pu.UsageView(
        (
            pu.Window("Session", 40, NOW + timedelta(hours=2)),
            pu.Window("Week", 63, NOW + timedelta(days=3)),
            pu.Window("Fable", 20, NOW + timedelta(days=3)),
        ),
        NOW,
        "WARNING: " + "rate limited " * 12,
    )


def state(remaining: int, tokens: int = 100_000, previous: int | None = None) -> cw.CacheState:
    ttl = 300 if previous else 3600
    return cw.CacheState(NOW.isoformat(), ttl, "5m", "e", remaining, remaining > 0, tokens, previous)


def roots() -> list[cw.TreeNode]:
    parent = cw.TreeNode(
        cw.SessionRow(
            "aaaaaaaa-1", "日本語プロジェクト", "A parent title " * 6, "/x", state(3000), model="claude-sonnet-5-5"
        )
    )
    for n, remaining in enumerate((200, -90, -400, -500)):
        parent.children.append(
            cw.TreeNode(
                cw.SessionRow(
                    f"child{n}xx",
                    "p",
                    "gp child " * 12,
                    "/y",
                    state(remaining, 50_000, 3600 if n == 0 else None),
                    "aaaaaaaa-1",
                    "gp",
                    n == 0,
                )
            )
        )
    return [parent]


def logins() -> list[ca.Login]:
    return [
        ca.Login(Path.home() / ".claude", True, "someone@example.com", "Max 5x", NOW + timedelta(days=29)),
        ca.Login(Path.home() / ".claude-other", False),
    ]


def frame(width: int, colour: bool, **kw) -> list[str]:
    return cw.compose_frame(
        now=NOW, width=width, colour=colour, roots=roots(), view=usage_view(), logins=logins(), cal=CAL, **kw
    ).split("\n")


def is_boxed(line: str) -> bool:
    return ESCAPE.sub("", line)[:1] in ("+", "|", "╭", "│", "╰")


class WidthTests(unittest.TestCase):
    def test_every_boxed_line_is_exactly_the_frame_width(self):
        for colour in (False, True):
            for width in WIDTHS:
                lines = frame(width, colour)
                for line in lines:
                    visible = cw.visible_width(line)
                    self.assertLessEqual(visible, width, (colour, width, line))
                    if is_boxed(line):
                        self.assertEqual(visible, width, (colour, width, line))
                self.assertEqual(cw.visible_width(lines[0]), width)  # the banner, clock right-aligned
                if not colour:
                    self.assertNotIn("\x1b", "\n".join(lines))

    def test_widths_hold_with_selection_flash_help_and_a_short_pane(self):
        ui = cw.ViewState(selected="child0xx", show_help=True)
        flash = cw.Flash("Cache expiring: " + "long message " * 20, cw.ORANGE)
        for colour in (False, True):
            for width in WIDTHS:
                for height in (None, 12, 30):
                    lines = frame(width, colour, ui=ui, flash=flash, height=height)
                    if height is not None:
                        self.assertLessEqual(len(lines), height)
                    for line in lines:
                        self.assertLessEqual(cw.visible_width(line), width, (colour, width, height, line))
                        if is_boxed(line):
                            self.assertEqual(cw.visible_width(line), width, (colour, width, height, line))

    def test_minimum_width_constant(self):
        self.assertEqual(cw.MIN_WIDTH, 40)
        for colour in (False, True):
            for line in frame(cw.MIN_WIDTH, colour):
                if is_boxed(line):
                    self.assertEqual(cw.visible_width(line), cw.MIN_WIDTH)


class SideBySideTests(unittest.TestCase):
    def test_boxes_share_a_row_from_150_columns_only(self):
        wide = frame(cw.WIDE_MIN, False)
        self.assertTrue(any("Plan usage" in line and "Sign-in" in line for line in wide))
        narrow = frame(cw.WIDE_MIN - 1, False)
        self.assertFalse(any("Plan usage" in line and "Sign-in" in line for line in narrow))

    def test_joined_boxes_have_equal_height_and_aligned_borders(self):
        lines = frame(160, False)
        top = next(i for i, line in enumerate(lines) if "Plan usage" in line)
        cache = next(i for i, line in enumerate(lines) if "Prompt cache" in line)
        bottom = lines[cache - 1]
        self.assertTrue(bottom.startswith("+") and "++" in bottom and bottom.endswith("+"), bottom)
        # Usage has 4 rows (3 windows and the warning); sign-in wraps rather than crop, so it may be taller.
        # Either way both boxes share the taller height, which the border checks below confirm.
        self.assertGreaterEqual(cache - top, 4 + 2)
        seam = bottom.index("++") + 1  # where the right box starts
        for line in lines[top:cache]:
            self.assertIn(line[seam - 1], "+|", line)  # the left box's right border
            self.assertIn(line[seam], "+|", line)  # the right box's left border

    def test_one_box_alone_uses_the_full_width(self):
        lines = cw.compose_frame(
            now=NOW, width=160, colour=False, roots=roots(), view=usage_view(), logins=None, cal=CAL
        ).split("\n")
        self.assertTrue(all(cw.visible_width(line) == 160 for line in lines if is_boxed(line)))


class ColumnTests(unittest.TestCase):
    def table(self, width: int) -> list[str]:
        return cw.render_tree(roots(), NOW, False, width, cal=CAL).split("\n")

    def test_layout_bands(self):
        self.assertTrue(cw.layout_for(150).side_by_side)
        self.assertFalse(cw.layout_for(149).side_by_side)
        self.assertTrue(cw.layout_for(100).project_column)
        self.assertFalse(cw.layout_for(99).project_column)
        self.assertEqual(cw.layout_for(99).bar_cells, 12)
        self.assertTrue(cw.layout_for(80).session_column)
        self.assertFalse(cw.layout_for(79).session_column)
        self.assertEqual(cw.layout_for(79).bar_cells, 8)
        self.assertTrue(cw.layout_for(60).warmup_column)
        self.assertFalse(cw.layout_for(59).warmup_column)
        self.assertTrue(cw.layout_for(59).short_pill)
        self.assertEqual(cw.layout_for(59).bar_cells, 0)

    def test_full_layout_has_every_column(self):
        header = self.table(100)[1]
        for name in ("TIME", "STATE", "WARM-UP", "PROJECT", "SESSION", "TITLE"):
            self.assertIn(name, header)

    def test_under_100_drops_project_and_prefixes_the_parent_title(self):
        lines = self.table(90)
        self.assertNotIn("PROJECT", lines[1])
        self.assertIn("SESSION", lines[1])
        self.assertIn("日本語プロジェクト · A parent title", lines[3])
        self.assertRegex(lines[4], r"├─ gp: gp child")  # a child leads its title with the branch glyph

    def test_under_80_drops_session_too(self):
        lines = self.table(70)
        self.assertNotIn("SESSION", lines[1])
        self.assertNotIn("aaaaaaaa", "\n".join(lines))
        self.assertIn("WARM-UP", lines[1])

    def test_under_60_is_time_pill_and_title_only(self):
        lines = self.table(45)
        self.assertEqual(lines[1].split(), ["|", "TIME", "S", "TITLE", "|"])
        self.assertRegex(lines[3], r"^\|  50m 00s\s+W 日本語")
        self.assertRegex(lines[4], r"^\|  3m 20s ↓5m\s+W ├─ ")
        self.assertRegex(lines[5], r"^\| -1m 30s\s+C ├─ ")
        self.assertNotIn("WARM ", "\n".join(lines))
        self.assertNotIn("≈", "\n".join(lines[2:8]))


class UsageAndTitleTests(unittest.TestCase):
    def bars(self, width: int) -> list[str]:
        lines = cw.render_usage(usage_view(), NOW, 300, False, width)
        return [line for line in lines if line.startswith("| Session")]

    def test_bar_cells_by_width(self):
        for width, cells in ((160, 20), (100, 20), (90, 12), (70, 8)):
            line = self.bars(width)[0]
            self.assertEqual(sum(line.count(c) for c in "#."), cells, (width, line))

    def test_no_bar_under_60(self):
        line = self.bars(45)[0]
        self.assertNotIn("#", line)
        self.assertNotIn(".", line)
        self.assertIn("40%", line)

    def test_usage_rows_drop_parts_before_cutting_text(self):
        for line in cw.render_usage(usage_view(), NOW, 300, False, 45)[1:4]:
            self.assertNotIn("…", line)

    def test_subtitle_goes_below_80_columns(self):
        self.assertIn("plan usage", cw.render_title(False, 80, NOW))
        self.assertNotIn("plan usage", cw.render_title(False, 79, NOW))
        self.assertEqual(cw.visible_width(cw.render_title(True, 79, NOW)), 79)
        self.assertEqual(cw.visible_width(cw.render_title(True, 45, NOW)), 45)

    def test_sign_in_keeps_everything_and_wraps_when_narrow(self):
        rows = cw.render_auth(logins(), NOW, inner=56)
        text = "\n".join(rows)
        self.assertIn("someone@example.com", text)
        self.assertIn("Max", text)
        self.assertIn("run:", text)
        self.assertNotIn("…", text)
        self.assertTrue(all(cw.visible_width(row) <= 56 for row in rows))
        coloured = cw.render_auth(logins(), NOW, colour=True, inner=56)
        self.assertTrue(all(cw.visible_width(row) <= 56 for row in coloured))
        self.assertTrue(all(row.count("\x1b[") == 0 or row.endswith(cw.RESET) or "\x1b[0m" in row for row in coloured))


if __name__ == "__main__":
    unittest.main()
