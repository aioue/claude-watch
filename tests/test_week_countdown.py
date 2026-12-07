"""Weekly countdown colours: red under 12 hours left, orange under 2 days. Offline."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from claude_watch import cli as cw
from claude_watch import usage as pu

NOW = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)


def week_view(left: timedelta, label: str = "Week") -> pu.UsageView:
    return pu.UsageView((pu.Window("Session", 10, NOW + timedelta(hours=2)), pu.Window(label, 5, NOW + left)), NOW)


class WeekCountdownColourTests(unittest.TestCase):
    def test_thresholds(self):
        self.assertEqual(cw._week_countdown_colour(11 * 3600 + 59 * 60), cw.RED)
        self.assertEqual(cw._week_countdown_colour(12 * 3600), cw.ORANGE)
        self.assertEqual(cw._week_countdown_colour(47 * 3600 + 59 * 60), cw.ORANGE)
        self.assertEqual(cw._week_countdown_colour(2 * 86400), None)
        self.assertEqual(cw._week_countdown_colour(6 * 86400), None)

    def test_week_countdown_is_painted_only_when_colour_is_on(self):
        plain = "\n".join(cw.render_usage(week_view(timedelta(hours=5)), NOW, 300, colour=False))
        self.assertNotIn("\x1b[", plain)
        coloured = "\n".join(cw.render_usage(week_view(timedelta(hours=5)), NOW, 300, colour=True))
        self.assertIn(cw.RED + "in 5h 00m" + cw.RESET, coloured)

    def test_week_orange_between_12_hours_and_2_days(self):
        text = "\n".join(cw.render_usage(week_view(timedelta(hours=36)), NOW, 300, colour=True))
        week_line = next(line for line in text.splitlines() if "Week" in line)
        self.assertIn(cw.ORANGE, week_line)

    def test_fable_uses_the_same_countdown_colour(self):
        text = "\n".join(cw.render_usage(week_view(timedelta(hours=3), label="Fable"), NOW, 300, colour=True))
        fable_line = next(line for line in text.splitlines() if "Fable" in line)
        self.assertIn(cw.RED, fable_line)

    def test_session_countdown_is_not_coloured_by_week_rule(self):
        view = pu.UsageView((pu.Window("Session", 10, NOW + timedelta(hours=2)),), NOW)
        text = "\n".join(cw.render_usage(view, NOW, 300, colour=True))
        session_line = next(line for line in text.splitlines() if "Session" in line)
        self.assertNotIn(cw.RED, session_line.split("resets")[1])
        self.assertNotIn(cw.ORANGE, session_line.split("resets")[1])


if __name__ == "__main__":
    unittest.main()
