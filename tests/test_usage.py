"""Plan usage: token handling, parsing, caching, back-off and rendering. Offline; fakes only."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from claude_watch import cli as cw
from claude_watch import usage as pu

NOW = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)
FAKE_TOKEN = "sk-ant-oat-FAKE-TOKEN-123"  # a made-up value; it must never reach the cache or the output
SAMPLE = {
    "five_hour": {"utilization": 52, "resets_at": (NOW + timedelta(hours=2)).isoformat()},
    "seven_day": {"utilization": 7, "resets_at": (NOW + timedelta(days=2)).isoformat()},
}


def completed(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


class TokenTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(pu.sys, "platform", "darwin")  # the Keychain path
        patch.start()
        self.addCleanup(patch.stop)

    def test_token_found_in_nested_keychain_json(self):
        payload = json.dumps({"claudeAiOauth": {"accessToken": FAKE_TOKEN, "refreshToken": "r"}})
        self.assertEqual(pu.read_token(runner=lambda *a, **k: completed(payload + "\n")), FAKE_TOKEN)

    def test_runner_gets_the_expected_security_command(self):
        seen = {}

        def runner(args, **kwargs):
            seen["args"] = args
            return completed(json.dumps({"accessToken": FAKE_TOKEN}))

        pu.read_token(runner=runner)
        self.assertEqual(seen["args"], ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"])

    def test_denied_access_error_does_not_echo_the_output(self):
        with self.assertRaises(pu.UsageError) as caught:
            pu.read_token(runner=lambda *a, **k: completed(FAKE_TOKEN, returncode=44))
        self.assertNotIn(FAKE_TOKEN, str(caught.exception))

    def test_malformed_item_error_does_not_echo_the_output(self):
        with self.assertRaises(pu.UsageError) as caught:
            pu.read_token(runner=lambda *a, **k: completed(f"not json {FAKE_TOKEN}"))
        self.assertNotIn(FAKE_TOKEN, str(caught.exception))

    def test_missing_token_key(self):
        with self.assertRaisesRegex(pu.UsageError, "no access token"):
            pu.read_token(runner=lambda *a, **k: completed(json.dumps({"other": 1})))

    def test_runner_failure(self):
        def boom(*a, **k):
            raise OSError("no security binary")

        with self.assertRaisesRegex(pu.UsageError, "could not run"):
            pu.read_token(runner=boom)


class CredentialsFileTests(unittest.TestCase):
    """Off macOS the token is read from Claude Code's .credentials.json."""

    def setUp(self):
        patch = mock.patch.object(pu.sys, "platform", "linux")
        patch.start()
        self.addCleanup(patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write(self, payload: str) -> None:
        (self.dir / ".credentials.json").write_text(payload)

    def test_token_from_config_dir_env(self):
        self.write(json.dumps({"claudeAiOauth": {"accessToken": FAKE_TOKEN, "refreshToken": "r"}}))
        with mock.patch.dict(pu.os.environ, {"CLAUDE_CONFIG_DIR": str(self.dir)}):
            self.assertEqual(pu.read_token(), FAKE_TOKEN)

    def test_token_from_dot_claude_by_default(self):
        (self.dir / ".claude").mkdir()
        (self.dir / ".claude" / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": FAKE_TOKEN}})
        )
        env = {k: v for k, v in pu.os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
        with (
            mock.patch.dict(pu.os.environ, env, clear=True),
            mock.patch.object(pu.Path, "home", return_value=self.dir),
        ):
            self.assertEqual(pu.read_token(), FAKE_TOKEN)

    def test_failures_never_echo_the_file(self):
        with self.assertRaises(pu.UsageError):
            pu.read_credentials_file(self.dir)  # no file
        for bad in (f"not json {FAKE_TOKEN}", json.dumps({"other": FAKE_TOKEN}), json.dumps({"claudeAiOauth": {}})):
            self.write(bad)
            with self.assertRaises(pu.UsageError) as caught:
                pu.read_credentials_file(self.dir)
            self.assertNotIn(FAKE_TOKEN, str(caught.exception))

    def test_other_keys_are_not_mistaken_for_the_oauth_token(self):
        self.write(json.dumps({"mcpOAuth": {"accessToken": FAKE_TOKEN}}))
        with self.assertRaises(pu.UsageError):
            pu.read_credentials_file(self.dir)


class LegacyCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.legacy = self.base / "cache-watch-old" / "usage.json"
        self.new = self.base / "claude-watch-new" / "usage.json"
        self.legacy.parent.mkdir()
        self.legacy.write_text('{"old": true}')

    def test_copies_the_old_cache_when_the_new_one_is_missing(self):
        pu.migrate_legacy_cache(self.new, self.legacy)
        self.assertEqual(self.new.read_text(), '{"old": true}')
        self.assertTrue(self.legacy.exists())  # copied, not moved

    def test_never_overwrites_an_existing_new_cache(self):
        self.new.parent.mkdir()
        self.new.write_text('{"new": true}')
        pu.migrate_legacy_cache(self.new, self.legacy)
        self.assertEqual(self.new.read_text(), '{"new": true}')

    def test_nothing_to_do_without_a_legacy_file(self):
        self.legacy.unlink()
        pu.migrate_legacy_cache(self.new, self.legacy)
        self.assertFalse(self.new.exists())

    def test_default_cache_read_triggers_the_migration(self):
        record = {"fetched_at": "2026-12-07T05:00:00+00:00", "data": {}, "blocked_until": None}
        self.legacy.write_text(json.dumps(record))
        with (
            mock.patch.object(pu, "DEFAULT_CACHE", self.new),
            mock.patch.object(pu, "LEGACY_CACHE", self.legacy),
        ):
            pu.read_cached(self.new)
        self.assertTrue(self.new.exists())


class ParseTests(unittest.TestCase):
    def test_session_and_week_windows(self):
        session, week = pu.parse_usage(SAMPLE)
        self.assertEqual((session.label, session.used), ("Session", 52.0))
        self.assertEqual(session.resets_at, NOW + timedelta(hours=2))
        self.assertEqual((week.label, week.used), ("Week", 7.0))

    def test_missing_and_null_fields_are_none(self):
        session, week = pu.parse_usage({"five_hour": {"utilization": None}})
        self.assertIsNone(session.used)
        self.assertIsNone(session.resets_at)
        self.assertIsNone(week.used)

    def test_epoch_reset_time(self):
        data = {"five_hour": {"utilization": 1, "resets_at": 1794865800}}
        self.assertEqual(pu.parse_usage(data)[0].resets_at, datetime.fromtimestamp(1794865800, tz=UTC))


class FakeFetch:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, 0

    def __call__(self, token):
        self.calls += 1
        assert token == FAKE_TOKEN
        if self.error:
            raise self.error
        return self.result


class CacheTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self._tmp.name) / "usage.json"

    def tearDown(self):
        self._tmp.cleanup()

    def read(self):
        return FAKE_TOKEN

    def test_fetch_then_cache_without_the_token(self):
        fetch = FakeFetch(SAMPLE)
        view = pu.get_usage(NOW, self.cache, 300, read=self.read, fetch=fetch)
        self.assertEqual(view.windows[0].used, 52.0)
        self.assertEqual(fetch.calls, 1)
        self.assertNotIn(FAKE_TOKEN, self.cache.read_text())

    def test_fresh_cache_skips_the_network(self):
        pu.get_usage(NOW, self.cache, 300, read=self.read, fetch=FakeFetch(SAMPLE))
        fetch = FakeFetch(SAMPLE)
        view = pu.get_usage(NOW + timedelta(minutes=4), self.cache, 300, read=self.read, fetch=fetch)
        self.assertEqual(fetch.calls, 0)
        self.assertEqual(view.windows[1].used, 7.0)

    def test_after_interval_it_refreshes(self):
        pu.get_usage(NOW, self.cache, 300, read=self.read, fetch=FakeFetch(SAMPLE))
        fetch = FakeFetch(SAMPLE)
        pu.get_usage(NOW + timedelta(minutes=6), self.cache, 300, read=self.read, fetch=fetch)
        self.assertEqual(fetch.calls, 1)

    def test_rate_limit_keeps_old_numbers_warns_and_backs_off(self):
        pu.get_usage(NOW, self.cache, 300, read=self.read, fetch=FakeFetch(SAMPLE))
        later = NOW + timedelta(minutes=6)
        limited = FakeFetch(error=pu.RateLimited(retry_after=600))
        view = pu.get_usage(later, self.cache, 300, read=self.read, fetch=limited)
        self.assertEqual(view.windows[0].used, 52.0)
        self.assertIn("rate limited", view.warning)
        self.assertIn("showing data from", view.warning)
        # Still inside the back-off: no new request at all.
        blocked = FakeFetch(SAMPLE)
        view = pu.get_usage(later + timedelta(minutes=5), self.cache, 300, read=self.read, fetch=blocked)
        self.assertEqual(blocked.calls, 0)
        self.assertIn("next try after", view.warning)

    def test_rate_limit_without_earlier_data(self):
        view = pu.get_usage(NOW, self.cache, 300, read=self.read, fetch=FakeFetch(error=pu.RateLimited(None)))
        self.assertIsNone(view.windows[0].used)
        self.assertIn("no earlier data", view.warning)

    def test_other_failures_warn_and_back_off_for_one_interval(self):
        view = pu.get_usage(NOW, self.cache, 300, read=self.read, fetch=FakeFetch(error=pu.UsageError("boom")))
        self.assertIn("WARNING: boom", view.warning)
        again = FakeFetch(SAMPLE)
        pu.get_usage(NOW + timedelta(seconds=60), self.cache, 300, read=self.read, fetch=again)
        self.assertEqual(again.calls, 0)

    def test_keychain_failure_is_reported(self):
        def denied():
            raise pu.UsageError("Keychain item not found")

        view = pu.get_usage(NOW, self.cache, 300, read=denied, fetch=FakeFetch(SAMPLE))
        self.assertIn("Keychain item not found", view.warning)


class HttpTests(unittest.TestCase):
    def test_429_becomes_rate_limited_with_retry_after(self):
        headers = {"Retry-After": "90"}

        def opener(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 429, "Too Many", headers, None)

        with self.assertRaises(pu.RateLimited) as caught:
            pu.fetch_usage(FAKE_TOKEN, opener=opener)
        self.assertEqual(caught.exception.retry_after, 90)

    def test_request_carries_the_expected_headers(self):
        seen = {}

        class Body:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return json.dumps(SAMPLE).encode()

        def opener(request, timeout):
            seen["headers"] = {k.lower(): v for k, v in request.header_items()}
            seen["url"] = request.full_url
            return Body()

        self.assertEqual(pu.fetch_usage(FAKE_TOKEN, opener=opener), SAMPLE)
        self.assertEqual(seen["url"], pu.USAGE_URL)
        self.assertEqual(seen["headers"]["authorization"], f"Bearer {FAKE_TOKEN}")
        self.assertEqual(seen["headers"]["anthropic-beta"], pu.USAGE_BETA)
        self.assertTrue(seen["headers"]["user-agent"].startswith("claude-code/"))

    def test_network_error(self):
        def opener(request, timeout):
            raise urllib.error.URLError("offline")

        with self.assertRaisesRegex(pu.UsageError, "could not reach"):
            pu.fetch_usage(FAKE_TOKEN, opener=opener)


class RenderTests(unittest.TestCase):
    def test_header_shows_percent_reset_and_countdown(self):
        view = pu.UsageView(pu.parse_usage(SAMPLE), NOW)
        text = "\n".join(cw.render_usage(view, NOW, 300))
        self.assertIn("Plan usage", text)
        self.assertIn("52%", text)
        self.assertIn("7%", text)
        self.assertIn("in 2h 00m", text)
        self.assertIn("fetched", text)
        self.assertIn("next", text)

    def test_warning_is_shown(self):
        view = pu.UsageView(
            (pu.Window("Session", None, None), pu.Window("Week", None, None)), None, "WARNING: rate limited"
        )
        lines = cw.render_usage(view, NOW, 300)
        self.assertIn("WARNING: rate limited", lines[-2])  # inside the box, above its bottom edge
        self.assertIn("not fetched yet", lines[0])
        self.assertIn("n/a", lines[1])
        self.assertIn("reset time not available", lines[1])

    def test_json_payload_has_usage_and_sessions(self):
        view = pu.UsageView(pu.parse_usage(SAMPLE), NOW)
        data = cw.usage_to_dict(view)
        self.assertEqual(data["windows"][0]["used_percent"], 52.0)
        self.assertNotIn(FAKE_TOKEN, json.dumps(data))


if __name__ == "__main__":
    unittest.main()
