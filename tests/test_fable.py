"""The Fable weekly limit is shown under the session line. Offline."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

from claude_watch import cli as cw
from claude_watch import usage as pu

NOW = datetime(2026, 11, 24, 12, 0, 0, tzinfo=UTC)
DATA = {
    "five_hour": {"utilization": 36, "resets_at": "2026-11-24T23:50:00+00:00"},
    "seven_day": {"utilization": 5, "resets_at": "2026-11-26T08:00:00+00:00"},
    "limits": [
        {
            "kind": "weekly_scoped",
            "percent": 3,
            "resets_at": "2026-11-26T08:00:00+00:00",
            "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
        },
    ],
}


class FableTests(unittest.TestCase):
    def test_fable_window_parsed(self):
        labels = {w.label: w for w in pu.parse_usage(DATA)}
        self.assertEqual(labels["Fable"].used, 3.0)

    def test_no_fable_when_absent(self):
        data = {k: v for k, v in DATA.items() if k != "limits"}
        self.assertNotIn("Fable", [w.label for w in pu.parse_usage(data)])

    def test_other_scoped_limits_are_ignored(self):
        data = {
            **DATA,
            "limits": [{"kind": "weekly_scoped", "percent": 9, "scope": {"model": {"display_name": "Opus"}}}],
        }
        self.assertNotIn("Fable", [w.label for w in pu.parse_usage(data)])

    def test_fable_row_sits_under_session(self):
        view = pu.UsageView(pu.parse_usage(DATA), NOW)
        lines = cw.render_usage(view, NOW, 300)
        labels = [line.split()[1] for line in lines[1:4]]
        self.assertEqual(labels, ["Session", "Fable", "Week"])


if __name__ == "__main__":
    unittest.main()
