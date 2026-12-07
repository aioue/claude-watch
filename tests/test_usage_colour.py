"""Session usage colours: red over 90%, orange over 70%, green otherwise. Offline."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from claude_watch import cli as cw
from claude_watch import usage as pu

NOW = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)


def view(session: float | None, week: float | None = 7) -> pu.UsageView:
    windows = (
        pu.Window("Session", session, NOW + timedelta(hours=2)),
        pu.Window("Week", week, NOW + timedelta(days=2)),
    )
    return pu.UsageView(windows, NOW)


class UsageColourTests(unittest.TestCase):
    def test_thresholds(self):
        self.assertEqual(cw._usage_colour(91), cw.RED)
        self.assertEqual(cw._usage_colour(90), cw.ORANGE)
        self.assertEqual(cw._usage_colour(71), cw.ORANGE)
        self.assertEqual(cw._usage_colour(70), cw.GREEN)
        self.assertEqual(cw._usage_colour(7), cw.GREEN)
        self.assertIsNone(cw._usage_colour(None))

    def test_week_is_coloured_like_session(self):
        text = "\n".join(cw.render_usage(view(95, week=75), NOW, 300, colour=True))
        session_line = next(line for line in text.splitlines() if "Session" in line)
        week_line = next(line for line in text.splitlines() if "Week" in line)
        self.assertIn(f"{cw.RED}{'95%':>4}", session_line)
        self.assertIn(f"{cw.ORANGE}{'75%':>4}", week_line)
        self.assertIn(f"{cw.RED}━", session_line)  # the bar fill takes the same colour

    def test_warning_is_orange_inside_the_box(self):
        warned = pu.UsageView(view(5).windows, NOW, "WARNING: rate limited")
        lines = cw.render_usage(warned, NOW, 300, colour=True)
        self.assertTrue(any(f"{cw.ORANGE}WARNING: rate limited{cw.RESET}" in line for line in lines[1:-1]))

    def test_no_colour_when_disabled(self):
        text = "\n".join(cw.render_usage(view(95), NOW, 300, colour=False))
        self.assertNotIn("\x1b[", text)

    def test_padding_applied_before_colour(self):
        session_line = [line for line in cw.render_usage(view(75), NOW, 300, colour=True) if "Session" in line][0]
        self.assertIn(f"{cw.ORANGE}{'75%':>4}{cw.RESET}", session_line)


if __name__ == "__main__":
    unittest.main()
