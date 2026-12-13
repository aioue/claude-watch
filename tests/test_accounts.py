"""Plan usage for the Claude accounts other than this process's own: own token, cache and back-off each. Offline."""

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

from claude_watch import auth as claude_auth
from claude_watch import cli as cw
from claude_watch import usage as pu

NOW = datetime(2026, 12, 7, 5, 0, 0, tzinfo=UTC)
ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
REAL_READ_TOKEN = pu.read_token  # setUp patches it to raise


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
        # The fake HOME is the only one the code sees; CLAUDE_CONFIG_DIR is unset, so ~/.claude is the own account.
        # The real Keychain and network are never touched: tests pass read and fetch, and these raise if reached.
        patches = [
            mock.patch.object(Path, "home", return_value=self.home),
            mock.patch.object(claude_auth, "DEFAULT_CONFIG", self.default),
            mock.patch.dict("os.environ"),
            mock.patch.object(pu, "read_token", side_effect=AssertionError("unexpected Keychain read")),
            mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("unexpected request")),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        self.read = mock.Mock(side_effect=lambda config_dir: f"token-for-{config_dir}")
        self.fetch = mock.Mock(side_effect=lambda token: self.endpoint(20 if "work" in token else 70))

    @staticmethod
    def endpoint(used: float) -> dict:
        resets = (NOW + timedelta(hours=2)).isoformat()
        return {
            "five_hour": {"utilization": used, "resets_at": resets},
            "seven_day": {"utilization": used / 2, "resets_at": (NOW + timedelta(days=3)).isoformat()},
        }

    def capture(
        self, home: Path, session: float = 30, week: float = 50, at: datetime = NOW, base: datetime = NOW
    ) -> None:
        account = pu.home_account(home)
        pu.save_statusline(payload(session, week, base), at, pu.statusline_path(self.cache, account), account)

    def others(self, homes=None, now=NOW, fetch=None):
        homes = homes or [self.default, self.work, self.ei]
        return pu.other_accounts(homes, self.cache, now, 300, read=self.read, fetch=fetch or self.fetch)

    def test_other_accounts_are_fetched_with_their_own_token_and_the_own_account_is_not(self):
        found = self.others()
        self.assertEqual([a.home for a in found], [self.work, self.ei])
        self.assertEqual(sorted(c.args[0] for c in self.read.call_args_list), [str(self.ei), str(self.work)])
        work = found[0].view
        self.assertEqual([(w.label, w.used) for w in work.windows], [("Session", 20.0), ("Week", 10.0)])
        self.assertEqual(work.fetched_at, NOW)
        self.assertIsNone(work.source)

    def test_each_account_has_its_own_cache_file_and_the_default_cache_is_untouched(self):
        self.others()
        self.assertFalse(self.cache.exists())
        work = pu.usage_cache_path(self.cache, pu.home_account(self.work))
        ei = pu.usage_cache_path(self.cache, pu.home_account(self.ei))
        self.assertNotEqual(work, ei)
        self.assertEqual(pu.usage_cache_path(self.cache, None), self.cache)
        self.assertEqual(json.loads(work.read_text())["data"]["five_hour"]["utilization"], 20)
        self.assertNotIn("token", work.read_text())

    def test_each_account_is_asked_at_most_once_per_interval(self):
        self.others()
        self.others(now=NOW + timedelta(minutes=2))
        self.assertEqual(self.fetch.call_count, 2)  # one per account
        self.others(now=NOW + timedelta(minutes=6))
        self.assertEqual(self.fetch.call_count, 4)

    def test_a_rate_limited_account_backs_off_alone(self):
        def fetch(token):
            if "work" in token:
                raise pu.RateLimited(None)
            return self.endpoint(70)

        found = self.others(fetch=fetch)
        self.assertIn("429", found[0].view.warning)
        self.assertIsNone(found[1].view.warning)
        self.assertEqual(found[1].view.windows[0].used, 70.0)
        # The own account's back-off is a different file, so it is not blocked either.
        self.assertFalse(self.cache.exists())

    def test_fresh_capture_is_used_without_a_request(self):
        self.capture(self.work, 30, 50)
        found = self.others(homes=[self.work])
        self.assertEqual([(w.label, w.used) for w in found[0].view.windows], [("Session", 30.0), ("Week", 50.0)])
        self.assertEqual(found[0].view.source, pu.STATUSLINE_SOURCE)
        self.fetch.assert_not_called()
        self.read.assert_not_called()

    def test_stale_capture_falls_back_to_the_endpoint(self):
        self.capture(self.work, at=NOW - timedelta(minutes=30))
        found = self.others(homes=[self.work])
        self.assertIsNone(found[0].view.source)
        self.assertEqual(self.fetch.call_count, 1)

    def test_no_other_home_asks_nothing(self):
        self.assertEqual(self.others(homes=[self.default]), [])
        self.fetch.assert_not_called()

    def test_own_account_follows_claude_config_dir(self):
        with mock.patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(self.work)}):
            self.assertEqual([a.home for a in self.others()], [self.default, self.ei])
        self.assertIn(None, [c.args[0] for c in self.read.call_args_list])  # ~/.claude runs with the variable unset

    def test_get_usage_reads_the_named_accounts_cache(self):
        self.others(homes=[self.work])
        view = pu.get_usage(NOW, self.cache, 300, read=self.read, fetch=self.fetch, config_dir=str(self.work))
        self.assertEqual(view.windows[0].used, 20.0)
        self.assertEqual(self.fetch.call_count, 1)  # from its cache, not asked again

    def test_read_token_uses_the_named_accounts_keychain_item(self):
        runner = mock.Mock(return_value=mock.Mock(returncode=0, stdout=json.dumps({"accessToken": "t"})))
        with mock.patch.object(pu.sys, "platform", "darwin"):
            self.assertEqual(REAL_READ_TOKEN(runner=runner, config_dir=str(self.work)), "t")
            self.assertEqual(REAL_READ_TOKEN(runner=runner, config_dir=None), "t")
        services = [c.args[0][3] for c in runner.call_args_list]
        self.assertEqual(services, [pu.keychain_service(str(self.work)), pu.KEYCHAIN_SERVICE])

    def test_each_account_gets_the_same_box_titled_with_its_home(self):
        self.capture(self.work, 30, 50)
        view = pu.UsageView((pu.Window("Session", 45, NOW + timedelta(hours=2)),), NOW)
        others = self.others(homes=[self.work])
        alone = cw.render_usage(view, NOW, 300, False, 100)
        for width in (45, 70, 100, 160):
            lines = cw.render_usage(view, NOW, 300, False, width, others=others)
            tops = [line for line in lines if line.startswith("+-")]
            self.assertEqual(len(tops), 4)  # two boxes, top and bottom border each
            self.assertEqual({len(line) for line in lines}, {width})
            if width >= 70:
                self.assertIn("Plan usage · ~/.claude ", tops[0])
                self.assertIn("Plan usage · ~/.claude-work", tops[2])
        # The rows are the single-account box's rows, unchanged; only the title names the account.
        lines = cw.render_usage(view, NOW, 300, False, 100, others=others)
        self.assertEqual(lines[1:-1][: len(alone) - 2], alone[1:-1])
        self.assertTrue(any("Session" in line and "30%" in line for line in lines))
        wide = cw.compose_frame(now=NOW, width=160, colour=True, roots=[], view=view, others=others, logins=[])
        plain = ESCAPE.sub("", wide)
        self.assertIn("Plan usage · ~/.claude-work", plain)
        self.assertIn(pu.STATUSLINE_SOURCE, plain)
        widths = {len(line) for line in plain.split("\n")[2:10]}
        self.assertEqual(widths, {160})  # the stacked usage boxes and Sign-in line up

    def side_by_side(self, homes, logins):
        windows = tuple(pu.Window(label, 45, NOW + timedelta(hours=2)) for label in ("Session", "Fable", "Week"))
        view = pu.UsageView(windows, NOW)
        others = [pu.AccountUsage(home, view) for home in homes]
        frame = cw.compose_frame(now=NOW, width=160, colour=False, roots=[], view=view, others=others, logins=logins)
        return frame.split("\n")

    def test_spare_usage_boxes_go_under_sign_in_with_no_empty_rows(self):
        logins = [
            claude_auth.Login(home, True, email=f"{home.name}@b.c") for home in (self.default, self.work, self.ei)
        ]
        lines = self.side_by_side([self.work, self.ei], logins)
        tops = [line for line in lines if "+- " in line]
        self.assertIn("Plan usage · ~/.claude ", tops[0])
        self.assertIn("Sign-in", tops[0])
        # The third account sits under Sign-in, beside the second.
        self.assertIn("Plan usage · ~/.claude-work", tops[1])
        self.assertIn("Plan usage · ~/.claude-ei", tops[1].split("++")[1])
        # Sign-in has exactly its three rows: no blank row before its bottom border.
        auth = [line.split("||")[1] for line in lines if "||" in line][:3]
        self.assertTrue(all("~/.claude" in row for row in auth))
        self.assertEqual({len(line) for line in lines[2:11]}, {160})

    def test_sign_in_never_grows_empty_rows_when_the_columns_differ(self):
        logins = [
            claude_auth.Login(home, True, email=f"{home.name}@b.c") for home in (self.default, self.work, self.ei)
        ]
        lines = self.side_by_side([self.work], logins)
        top = next(i for i, line in enumerate(lines) if "Sign-in" in line)
        self.assertTrue(lines[top + 4].endswith("-+"))  # three rows, then its bottom border
        self.assertEqual(lines[top + 5][-10:], " " * 10)  # blank space below it, beside the second usage box
        self.assertEqual({len(line) for line in lines[2:12]}, {160})

    def test_sign_in_is_at_least_three_rows(self):
        lines = self.side_by_side([], [claude_auth.Login(self.default, True, email="a@b.c")])
        top = next(i for i, line in enumerate(lines) if "Sign-in" in line)
        bottom = next(i for i in range(top + 1, len(lines)) if lines[i].rstrip().endswith("-+"))
        self.assertGreaterEqual(bottom - top - 1, 3)

    def test_frame_without_others_is_unchanged(self):
        view = pu.UsageView((pu.Window("Session", 45, NOW + timedelta(hours=2)),), NOW)
        self.assertEqual(
            cw.render_usage(view, NOW, 300, False, 100, others=[]), cw.render_usage(view, NOW, 300, False, 100)
        )
        self.assertNotIn("~/", "\n".join(cw.render_usage(view, NOW, 300, False, 100)))
        self.assertIn("+- Plan usage -", cw.render_usage(view, NOW, 300, False, 100)[0])

    def test_json_lists_the_other_accounts(self):
        entries = cw.accounts_to_dict(self.others(homes=[self.work]))
        self.assertEqual([e["home"] for e in entries], [str(self.work)])
        self.assertEqual(
            [(w["label"], w["used_percent"]) for w in entries[0]["windows"]], [("Session", 20.0), ("Week", 10.0)]
        )

    def test_main_asks_only_signed_in_homes(self):
        now = datetime.now(UTC)
        self.capture(self.default, at=now, base=now)
        self.capture(self.work, at=now, base=now)
        projects = [home / "projects" for home in (self.default, self.work, self.ei)]
        for path in projects:
            path.mkdir()
        logins = [
            claude_auth.Login(self.default, True),
            claude_auth.Login(self.work, True),
            claude_auth.Login(self.ei, False, expired=True),
        ]
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(claude_auth, "read_logins", return_value=logins):
            code = cw.main(
                ["--json", "--no-auth", "--usage-cache", str(self.cache)]
                + [arg for path in projects for arg in ("--projects", str(path))]
            )
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        # ~/.claude-ei's sign-in expired, so it is never asked; the work capture is fresh, so no request at all.
        self.assertEqual([a["home"] for a in data["accounts"]], [str(self.work)])
        self.assertEqual(data["accounts"][0]["source"], pu.STATUSLINE_SOURCE)
        self.assertEqual(data["usage"]["source"], pu.STATUSLINE_SOURCE)


if __name__ == "__main__":
    unittest.main()
