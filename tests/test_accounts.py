"""Plan usage for the Claude accounts other than the endpoint account, from status-line captures only. Offline."""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
import urllib.request
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from claude_watch import cli as cw
from claude_watch import usage as pu

NOW = datetime(2026, 12, 7, 5, 0, 0, tzinfo=UTC)
ESCAPE = re.compile(r"\x1b\[[0-9;]*m")


def payload(session: float, week: float, base: datetime = NOW) -> dict:
    return {
        "rate_limits": {
            "five_hour": {"used_percentage": session, "resets_at": (base + timedelta(hours=2)).timestamp()},
            "seven_day": {"used_percentage": week, "resets_at": (base + timedelta(days=3)).timestamp()},
        }
    }


class AccountTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.cache = self.home / ".cache" / "usage.json"
        self.cache.parent.mkdir()
        self.default, self.work, self.ei = (self.home / n for n in (".claude", ".claude-work", ".claude-ei"))
        for path in (self.default, self.work, self.ei):
            path.mkdir()
        # The fake HOME is the only one the code sees; CLAUDE_CONFIG_DIR is unset, so ~/.claude is the endpoint account.
        patches = [
            mock.patch.object(Path, "home", return_value=self.home),
            mock.patch.dict("os.environ"),
            mock.patch.object(pu, "read_token", side_effect=AssertionError("no Keychain read for other accounts")),
            mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("no request for other accounts")),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

    def capture(
        self, home: Path, session: float = 30, week: float = 50, at: datetime = NOW, base: datetime = NOW
    ) -> None:
        account = pu.account_key(str(home))
        pu.save_statusline(payload(session, week, base), at, pu.statusline_path(self.cache, account), account)

    def others(self, homes=None, now=NOW):
        return pu.other_accounts(homes or [self.default, self.work, self.ei], self.cache, now)

    def test_other_account_capture_is_listed_and_the_endpoint_account_is_not(self):
        self.capture(self.default, 10, 10)
        self.capture(self.work, 30, 50)
        found = self.others()
        self.assertEqual([a.home for a in found], [self.work])
        self.assertEqual([(w.label, w.used) for w in found[0].view.windows], [("Session", 30.0), ("Week", 50.0)])
        self.assertEqual(found[0].view.source, pu.STATUSLINE_SOURCE)

    def test_stale_capture_is_hidden(self):
        self.capture(self.work, at=NOW - timedelta(minutes=30))
        self.assertEqual(self.others(), [])

    def test_windows_past_their_reset_are_dropped(self):
        self.capture(self.work)
        later = NOW + timedelta(hours=3)  # session reset 2h in; week still live; capture 3h old would be stale
        self.assertEqual(self.others(now=later), [])
        self.capture(self.work, at=later - timedelta(minutes=1))  # same resets_at: session over, week live
        found = self.others(now=later)
        self.assertEqual([w.label for w in found[0].view.windows], ["Week"])

    def test_no_capture_shows_nothing(self):
        self.assertEqual(self.others(), [])

    def test_endpoint_account_follows_claude_config_dir(self):
        self.capture(self.default)
        self.capture(self.work)
        with mock.patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(self.work)}):
            self.assertEqual([a.home for a in self.others()], [self.default])

    def test_reading_other_accounts_makes_no_endpoint_call(self):
        self.capture(self.work)
        self.capture(self.ei)
        self.assertEqual(len(self.others()), 2)  # read_token and urlopen raise if touched (see setUp)

    def test_get_usage_asks_the_endpoint_at_most_once_whatever_the_accounts(self):
        self.capture(self.work)
        self.capture(self.ei)
        fetch = mock.Mock(return_value={})
        pu.get_usage(NOW, self.cache, 300, read=lambda: "token", fetch=fetch)
        self.assertLessEqual(fetch.call_count, 1)

    def test_text_shows_the_account_under_its_tilde_path(self):
        self.capture(self.work, 30, 50)
        view = pu.UsageView((pu.Window("Session", 45, NOW + timedelta(hours=2)),), NOW)
        for width in (45, 70, 100, 160):
            text = "\n".join(cw.render_usage(view, NOW, 300, False, width, others=self.others()))
            self.assertIn(f"~/{self.work.relative_to(self.home)}", text)
            self.assertEqual({len(line) for line in text.split("\n")}, {width})
        wide = cw.compose_frame(now=NOW, width=160, colour=True, roots=[], view=view, others=self.others(), logins=[])
        self.assertIn(".claude-work", ESCAPE.sub("", wide))

    def test_frame_without_others_is_unchanged(self):
        view = pu.UsageView((pu.Window("Session", 45, NOW + timedelta(hours=2)),), NOW)
        self.assertEqual(
            cw.render_usage(view, NOW, 300, False, 100, others=[]), cw.render_usage(view, NOW, 300, False, 100)
        )

    def test_json_lists_the_other_accounts(self):
        self.capture(self.work, 30, 50)
        entries = cw.accounts_to_dict(self.others())
        self.assertEqual([e["home"] for e in entries], [str(self.work)])
        self.assertEqual(
            [(w["label"], w["used_percent"]) for w in entries[0]["windows"]], [("Session", 30.0), ("Week", 50.0)]
        )
        self.assertEqual(entries[0]["source"], pu.STATUSLINE_SOURCE)

    def test_main_json_has_accounts_and_never_requests(self):
        now = datetime.now(UTC)
        self.capture(self.default, at=now, base=now)
        self.capture(self.work, at=now, base=now)
        projects = [home / "projects" for home in (self.default, self.work)]
        for path in projects:
            path.mkdir()
        out = io.StringIO()
        with redirect_stdout(out):
            code = cw.main(
                ["--json", "--no-auth", "--usage-cache", str(self.cache)]
                + [arg for path in projects for arg in ("--projects", str(path))]
            )
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual([a["home"] for a in data["accounts"]], [str(self.work)])
        self.assertEqual(data["usage"]["source"], pu.STATUSLINE_SOURCE)  # the endpoint account's own capture


if __name__ == "__main__":
    unittest.main()
