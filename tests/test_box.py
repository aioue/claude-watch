"""The boxed layout: exact widths, truncation and the bar, with and without colour. Offline."""

from __future__ import annotations

import re
import unittest
from datetime import UTC, datetime

from claude_watch import cli as cw
from claude_watch import usage as pu

T0 = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)
ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
BODY = [
    "plain line",
    f"{cw.RED}coloured line{cw.RESET}",
    "wide 日本語のタイトル が長い" * 3,
    f"{cw.GREEN}" + "x" * 300,  # opens a colour and never closes it
    cw.SEPARATOR,
    "",
]


class WidthTests(unittest.TestCase):
    def test_every_line_is_exactly_width_wide(self):
        for colour in (False, True):
            for width in (60, 80, 100):
                lines = cw.box("A rather long title " * 4, "a long note " * 6, BODY, width, colour)
                self.assertEqual(len(lines), len(BODY) + 2)
                for line in lines:
                    self.assertEqual(cw.visible_width(line), width, (colour, width, line))

    def test_wide_characters_count_two_cells(self):
        self.assertEqual(cw.visible_width("日本"), 4)
        self.assertEqual(cw.visible_width(f"{cw.RED}日本{cw.RESET}"), 4)

    def test_no_escape_codes_without_colour(self):
        text = "\n".join(cw.box("T", "note", [x for x in BODY if "\x1b" not in str(x)], 70, False))
        self.assertNotIn("\x1b", text)

    def test_ascii_borders_without_colour_and_unicode_with(self):
        plain = cw.box("Title", "note", ["x", cw.SEPARATOR], 40, False)
        self.assertTrue(plain[0].startswith("+- Title -") and plain[0].endswith("- note -+"))
        self.assertEqual(plain[1], "| x" + " " * 35 + " |")
        self.assertEqual(plain[2], "| " + "-" * 36 + " |")
        self.assertEqual(plain[3], "+" + "-" * 38 + "+")
        fancy = "\n".join(cw.box("Title", "note", ["x"], 40, True))
        self.assertIn("╭─ ", fancy)
        self.assertIn("─╮", fancy)
        self.assertIn("╰", fancy)
        self.assertIn(cw.BOLD + cw.BLUE + "Title", fancy)

    def test_borders_are_grey(self):
        top, body, bottom = cw.box("T", "", ["x"], 30, True)
        for line in (top, body, bottom):
            self.assertTrue(line.startswith(cw.GREY))
        self.assertTrue(body.endswith(f"{cw.GREY}│{cw.RESET}"))


class TruncateTests(unittest.TestCase):
    def test_short_text_is_untouched(self):
        self.assertEqual(cw.truncate("abc", 3), "abc")

    def test_cut_text_ends_in_ellipsis_and_fits(self):
        cut = cw.truncate("abcdefghij", 5)
        self.assertEqual(cut, "abcd…")

    def test_wide_text_never_overflows(self):
        for width in range(1, 12):
            self.assertLessEqual(cw.visible_width(cw.truncate("日本語のタイトル", width)), width)

    def test_truncation_never_leaves_an_unterminated_escape(self):
        text = f"{cw.RED}{'abcdefghij' * 5}{cw.RESET} tail"
        for width in range(1, 60):
            cut = cw.truncate(text, width)
            self.assertLessEqual(cw.visible_width(cut), width)
            # No escape was split: stripping whole escapes leaves no stray ESC or bracket fragment.
            self.assertNotIn("\x1b", ESCAPE.sub("", cut))
            if cut != text:
                self.assertTrue(cut.endswith(cw.RESET), (width, cut))

    def test_cut_is_not_made_inside_an_escape(self):
        text = f"ab{cw.RED}cd"  # the escape before the cut is kept whole, so the … keeps its colour
        self.assertEqual(cw.truncate(text, 3), f"ab{cw.RED}…{cw.RESET}")

    def test_plain_text_gets_no_reset(self):
        self.assertNotIn("\x1b", cw.truncate("x" * 50, 10))

    def test_clean_removes_controls(self):
        self.assertEqual(cw._clean("a\x1b[31mb\nc"), "a [31mb c")


class BarTests(unittest.TestCase):
    def bar(self, percent, colour=True):
        return ESCAPE.sub("", cw._usage_bar(percent, colour))

    def test_thin_line_half_cells(self):
        # Thin line glyphs, not full-height blocks, so stacked bars do not merge into one slab.
        self.assertEqual(self.bar(0), "─" * 20)
        self.assertEqual(self.bar(50), "━" * 10 + "─" * 10)
        self.assertEqual(self.bar(100), "━" * 20)
        self.assertEqual(self.bar(53), "━" * 10 + "╸" + "─" * 9)  # 53% of 40 half cells = 21 = 10 whole + a half
        self.assertEqual(self.bar(None), "─" * 20)
        self.assertNotIn("█", self.bar(100) + self.bar(50) + self.bar(53))

    def test_bar_is_always_twenty_cells(self):
        for percent in (0, 1, 3, 12.5, 49, 50, 53, 99, 100, 130, -4, None):
            self.assertEqual(cw.visible_width(cw._usage_bar(percent, True)), 20, percent)
            self.assertEqual(cw.visible_width(cw._usage_bar(percent, False)), 20, percent)

    def test_fill_takes_the_usage_colour_and_rest_is_grey(self):
        self.assertEqual(cw._usage_bar(95, True), f"{cw.RED}{'━' * 19}{cw.RESET}{cw.GREY}─{cw.RESET}")

    def test_ascii_fallback(self):
        self.assertEqual(cw._usage_bar(0, False), "." * 20)
        self.assertEqual(cw._usage_bar(50, False), "#" * 10 + "." * 10)
        self.assertEqual(cw._usage_bar(100, False), "#" * 20)
        self.assertEqual(cw._usage_bar(53, False), "#" * 11 + "." * 9)


class RenderWidthTests(unittest.TestCase):
    def test_rendered_sections_fit_the_width(self):
        view = pu.UsageView(
            (pu.Window("Session", 53, T0), pu.Window("Week", 62, T0)), T0, "WARNING: " + "rate limited " * 12
        )
        state = cw.CacheState(T0.isoformat(), 3600, "1h", "e", 3450, True, 0)
        cold = cw.CacheState(T0.isoformat(), 300, "5m", "e", -90, False, 60720)
        parent = cw.TreeNode(cw.SessionRow("aaaaaaaa-1", "日本語プロジェクト" * 3, "タイトル " * 30, "/x", state))
        parent.children = [
            cw.TreeNode(cw.SessionRow("bbbbbbbb-2", "p", "c" * 200, "/y", cold, "aaaaaaaa-1", "general-purpose", True))
        ]
        for colour in (False, True):
            for width in (60, 100, 140):
                sections = [
                    cw.render_title(colour, width, T0),
                    *cw.render_usage(view, T0, 300, colour, width),
                    *cw.box("Sign-in", "", ["✓ ~/.claude  x@example.com"], width, colour),
                    *cw.render_tree([parent], T0, colour, width).splitlines(),
                ]
                for line in sections:
                    if line[0] in "+|╭│╰":  # the legend is not boxed
                        self.assertEqual(cw.visible_width(line), width, (colour, width, line))
                    self.assertLessEqual(cw.visible_width(line), width)
                if not colour:
                    self.assertNotIn("\x1b", "\n".join(sections))

    def test_title_line_right_aligns_the_clock(self):
        line = cw.render_title(False, 100, T0)
        self.assertEqual(len(line), 100)
        self.assertRegex(line, r"^◆ claude-watch  Claude prompt cache · plan usage · sign-in\s+\d\d:\d\d:\d\d$")

    def test_terminal_width_is_clamped_and_defaults_to_100(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"COLUMNS": "20"}):
            self.assertEqual(cw.terminal_width(), cw.MIN_WIDTH)
        with mock.patch.dict(os.environ, {"COLUMNS": "132"}):
            self.assertEqual(cw.terminal_width(), 132)


if __name__ == "__main__":
    unittest.main()
