"""Notification alerts for claude-watch. Offline: sends are faked, subprocess is mocked."""

from __future__ import annotations

import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from claude_watch import alerts as al

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def row(**kw) -> al.RowInfo:
    base = dict(
        session_id="s1",
        title="Dev Speakeasy",
        project="demo",
        expires_at=NOW + timedelta(minutes=4),
        warm=True,
        recache_tokens=340_000,
        recache_percent=2.1,
        ttl_seconds=3600,
        previous_ttl_seconds=None,
    )
    base.update(kw)
    return al.RowInfo(**base)


class AlerterTests(unittest.TestCase):
    def setUp(self):
        self.sent: list[tuple[str, str]] = []
        self.a = al.Alerter(send=lambda t, m: self.sent.append((t, m)) or True)

    def test_fires_with_message(self):
        out = self.a.check([row()], NOW)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].message, '"Dev Speakeasy" (demo) cache expires in 4m — re-warming ≈2.1% of session')
        self.assertEqual(self.sent, [(out[0].title, out[0].message)])

    def test_thresholds(self):
        cases = [
            (row(expires_at=NOW + timedelta(minutes=6)), 0),  # too early
            (row(expires_at=NOW + timedelta(minutes=5)), 1),  # boundary inclusive
            (row(expires_at=NOW), 0),  # already expired
            (row(expires_at=NOW - timedelta(seconds=1)), 0),
            (row(warm=False), 0),
            (row(recache_percent=0.9), 0),
            (row(recache_percent=1.0), 1),
        ]
        for r, n in cases:
            with self.subTest(r=r):
                self.assertEqual(len(al.Alerter(send=lambda t, m: True).check([r], NOW)), n)

    def test_once_only_and_rearm(self):
        r = row()
        self.assertEqual(len(self.a.check([r], NOW)), 1)
        self.assertEqual(self.a.check([r], NOW + timedelta(seconds=30)), [])
        self.assertEqual(len(self.sent), 1)
        later = NOW + timedelta(minutes=30)
        r2 = row(expires_at=later + timedelta(minutes=3))
        self.assertEqual(len(self.a.check([r2], later)), 1)

    def test_token_fallback(self):
        out = self.a.check([row(recache_percent=None, recache_tokens=340_000)], NOW)
        self.assertEqual(len(out), 1)
        self.assertIn("≈340k tokens", out[0].message)
        self.assertEqual(self.a.check([row(session_id="x", recache_percent=None, recache_tokens=49_999)], NOW), [])

    def test_ttl_drop_once(self):
        r = row(warm=False, ttl_seconds=300, previous_ttl_seconds=3600)
        out = self.a.check([r], NOW)
        self.assertEqual(len(out), 1)
        self.assertIn("5 minutes", out[0].message)
        self.assertEqual(self.a.check([r], NOW + timedelta(seconds=10)), [])
        for ttl, prev in [(3600, 3600), (300, 300), (300, None), (3600, 300)]:
            with self.subTest(ttl=ttl, prev=prev):
                self.assertEqual(
                    al.Alerter(send=lambda t, m: True).check(
                        [row(warm=False, ttl_seconds=ttl, previous_ttl_seconds=prev)], NOW
                    ),
                    [],
                )

    def test_prune(self):
        self.a.check([row()], NOW)
        self.assertEqual(len(self.a._seen), 1)
        self.a.check([], NOW + timedelta(hours=2, seconds=1))
        self.assertEqual(self.a._seen, {})

    def test_notify_argv_quoting(self):
        title = 'He said "hi" \\ done'
        with (
            mock.patch.object(al.sys, "platform", "darwin"),
            mock.patch.object(al.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
        ):
            self.assertTrue(al.notify(title, 'it\'s "x"'))
        argv = run.call_args.args[0]
        self.assertIn(title, argv)
        self.assertIn('it\'s "x"', argv)
        script = argv[argv.index("-e") + 1]
        self.assertIn("on run argv", script)
        self.assertNotIn("hi", script)
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_notify_failures(self):
        with mock.patch.object(al.sys, "platform", "darwin"):
            with mock.patch.object(al.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
                self.assertFalse(al.notify("a", "b"))
            with mock.patch.object(al.subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 5)):
                self.assertFalse(al.notify("a", "b"))
        with (
            mock.patch.object(al.sys, "platform", "linux"),
            mock.patch.object(al.shutil, "which", return_value=None),
            mock.patch.object(al.subprocess, "run") as run,
        ):
            self.assertFalse(al.notify("a", "b"))  # no notify-send: silently nothing
            run.assert_not_called()

    def test_notify_send_on_linux(self):
        with (
            mock.patch.object(al.sys, "platform", "linux"),
            mock.patch.object(al.shutil, "which", return_value="/usr/bin/notify-send"),
            mock.patch.object(al.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
        ):
            self.assertTrue(al.notify("-title", "body"))
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "notify-send")
        self.assertEqual(argv[-3:], ["--", "-title", "body"])


if __name__ == "__main__":
    unittest.main()
