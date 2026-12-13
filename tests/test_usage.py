"""Plan usage: token handling, parsing, caching, back-off and rendering. Offline; fakes only."""

from __future__ import annotations

import json
import os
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
        env = {k: v for k, v in pu.os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
        env_patch = mock.patch.dict(pu.os.environ, env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def service_for(self, config_dir: str) -> tuple[str, list]:
        calls = []

        def runner(args, **kwargs):
            calls.append(args)
            return completed(json.dumps({"accessToken": FAKE_TOKEN}))

        with mock.patch.dict(pu.os.environ, {"CLAUDE_CONFIG_DIR": config_dir}):
            pu.read_token(runner=runner)
        return calls[0][3], calls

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

    def test_empty_config_dir_is_the_default_service(self):
        service, _ = self.service_for("")
        self.assertEqual(service, "Claude Code-credentials")

    def test_config_dir_service_is_a_hash_of_the_literal_string(self):
        # Vectors from sha256 of the literal string; the same scheme matched two real Keychain items.
        service, _ = self.service_for("/home/user/.claude-work")
        self.assertEqual(service, "Claude Code-credentials-174d0719")
        self.assertEqual(pu.keychain_service("/home/user/.claude-two"), "Claude Code-credentials-4fe669e1")

    def test_hash_input_is_not_expanded_or_normalised_of_slashes(self):
        self.assertEqual(pu.keychain_service("/home/user/.claude-work/"), "Claude Code-credentials-aafbe2e8")
        self.assertNotEqual(
            pu.keychain_service("~/.claude-work"), pu.keychain_service(str(Path.home() / ".claude-work"))
        )

    def test_hash_input_is_nfc_normalised(self):
        self.assertEqual(pu.keychain_service("/h/caf\u00e9"), pu.keychain_service("/h/cafe\u0301"))

    def test_missing_per_dir_item_names_the_home_and_login_and_never_falls_back(self):
        calls = []

        def runner(args, **kwargs):
            calls.append(args)
            return completed("", returncode=44)

        home = str(Path.home() / ".claude-work")
        with (
            mock.patch.dict(pu.os.environ, {"CLAUDE_CONFIG_DIR": home}),
            self.assertRaises(pu.UsageError) as caught,
        ):
            pu.read_token(runner=runner)
        message = str(caught.exception)
        self.assertIn(pu.keychain_service(home), message)
        self.assertIn("CLAUDE_CONFIG_DIR=~/.claude-work claude auth login", message)
        self.assertEqual(len(calls), 1)  # no second lookup of the default item
        self.assertNotIn('Claude Code-credentials"', repr(calls))

    def test_missing_default_item_suggests_plain_login(self):
        with self.assertRaisesRegex(pu.UsageError, "`claude auth login`"):
            pu.read_token(runner=lambda *a, **k: completed("", returncode=44))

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


class StatuslineTests(unittest.TestCase):
    """Plan limits captured from Claude Code's status-line JSON (`--statusline`), instead of asking the endpoint."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.cache = self.dir / "usage.json"
        self.capture = pu.statusline_path(self.cache)
        # A fake home, and no CLAUDE_CONFIG_DIR unless a test sets one: never the real home.
        self.home = self.dir / "home"
        (self.home / ".claude").mkdir(parents=True)
        env = mock.patch.dict("os.environ", {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        mock.patch.dict("os.environ").start()
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        self.addCleanup(mock.patch.stopall)

    def tearDown(self):
        self._tmp.cleanup()

    def payload(self, **windows):
        """Status-line JSON as the docs show it: percent 0-100 and epoch-second resets."""
        limits = {
            "five_hour": {"used_percentage": 23.5, "resets_at": (NOW + timedelta(hours=2)).timestamp()},
            "seven_day": {"used_percentage": 41.2, "resets_at": (NOW + timedelta(days=3)).timestamp()},
        }
        limits.update(windows)
        return {"model": {"display_name": "Opus"}, "rate_limits": {k: v for k, v in limits.items() if v is not None}}

    def test_capture_lands_beside_the_cache(self):
        self.assertEqual(self.capture, self.dir / "usage.statusline.json")
        self.assertNotEqual(pu.statusline_path(self.dir / "other.json"), self.capture)

    def test_save_keeps_the_windows_and_a_timestamp(self):
        self.assertTrue(pu.save_statusline(self.payload(), NOW, self.capture))
        saved = json.loads(self.capture.read_text())
        self.assertEqual(saved["captured_at"], NOW.isoformat())
        self.assertEqual(saved["rate_limits"]["five_hour"]["used_percentage"], 23.5)
        self.assertNotIn("model", saved)

    def test_nothing_saved_without_usable_limits(self):
        for payload in (
            None,
            [],
            {},
            {"rate_limits": None},
            {"rate_limits": {}},
            {"rate_limits": {"five_hour": "x"}},
            {"rate_limits": {"five_hour": {"used_percentage": 5}}},
        ):
            self.assertFalse(pu.save_statusline(payload, NOW, self.capture))
        self.assertFalse(self.capture.exists())

    def test_one_missing_window_is_fine(self):
        self.assertTrue(pu.save_statusline(self.payload(seven_day=None), NOW, self.capture))
        self.assertNotIn("seven_day", json.loads(self.capture.read_text())["rate_limits"])

    def test_fresh_capture_replaces_the_request_entirely(self):
        pu.save_statusline(self.payload(), NOW, self.capture)
        fetch = FakeFetch(SAMPLE)
        view = pu.get_usage(
            NOW + timedelta(minutes=2), self.cache, 300, read=lambda: self.fail("token read"), fetch=fetch
        )
        self.assertEqual(fetch.calls, 0)
        self.assertEqual([w.used for w in view.windows], [23.5, 41.2])
        self.assertEqual(view.windows[0].resets_at, NOW + timedelta(hours=2))
        self.assertEqual(view.source, pu.STATUSLINE_SOURCE)
        self.assertEqual(view.fetched_at, NOW)
        self.assertFalse(self.cache.exists())  # the endpoint cache is left alone

    def test_stale_capture_falls_back_to_the_endpoint(self):
        pu.save_statusline(self.payload(), NOW, self.capture)
        fetch = FakeFetch(SAMPLE)
        view = pu.get_usage(
            NOW + timedelta(seconds=pu.STATUSLINE_MAX_AGE + 1), self.cache, 300, read=lambda: FAKE_TOKEN, fetch=fetch
        )
        self.assertEqual(fetch.calls, 1)
        self.assertIsNone(view.source)

    def test_endpoint_data_newer_than_the_capture_wins(self):
        pu.save_statusline(self.payload(), NOW, self.capture)
        later = NOW + timedelta(minutes=1)
        self.cache.write_text(json.dumps({"fetched_at": later.isoformat(), "data": SAMPLE}))
        view = pu.get_usage(later, self.cache, 300, fetch=FakeFetch(SAMPLE))
        self.assertIsNone(view.source)
        self.assertEqual(view.windows[0].used, 52.0)

    def test_window_past_its_reset_is_dropped_and_the_endpoint_fills_in(self):
        gone = {"used_percentage": 99, "resets_at": (NOW - timedelta(minutes=1)).timestamp()}
        pu.save_statusline(self.payload(five_hour=gone), NOW - timedelta(minutes=3), self.capture)
        self.cache.write_text(json.dumps({"fetched_at": (NOW - timedelta(hours=1)).isoformat(), "data": SAMPLE}))
        view = pu.get_usage(NOW, self.cache, 300, fetch=FakeFetch(error=pu.UsageError("must not be called")))
        self.assertEqual(view.source, pu.STATUSLINE_SOURCE)
        self.assertEqual(view.windows[0].used, 52.0)  # Session from the old endpoint data
        self.assertEqual(view.windows[1].used, 41.2)  # Week from the capture

    def test_all_windows_past_their_reset_means_no_capture(self):
        gone = {"used_percentage": 99, "resets_at": (NOW - timedelta(minutes=1)).timestamp()}
        pu.save_statusline(self.payload(five_hour=gone, seven_day=gone), NOW - timedelta(minutes=3), self.capture)
        fetch = FakeFetch(SAMPLE)
        pu.get_usage(NOW, self.cache, 300, read=lambda: FAKE_TOKEN, fetch=fetch)
        self.assertEqual(fetch.calls, 1)

    def test_scoped_windows_from_the_endpoint_survive(self):
        scoped = {
            **SAMPLE,
            "limits": [
                {
                    "kind": "weekly_scoped",
                    "scope": {"model": {"display_name": "Fable"}},
                    "percent": 12,
                    "resets_at": (NOW + timedelta(days=1)).isoformat(),
                }
            ],
        }
        self.cache.write_text(json.dumps({"fetched_at": (NOW - timedelta(hours=1)).isoformat(), "data": scoped}))
        pu.save_statusline(self.payload(), NOW, self.capture)
        view = pu.get_usage(NOW, self.cache, 300, fetch=FakeFetch(error=pu.UsageError("no")))
        self.assertEqual([w.label for w in view.windows], ["Session", "Week", "Fable"])
        self.assertEqual(view.windows[2].used, 12.0)
        self.assertEqual(view.windows[0].used, 23.5)

    def test_corrupt_capture_is_ignored(self):
        self.capture.write_text("{not json")
        fetch = FakeFetch(SAMPLE)
        pu.get_usage(NOW, self.cache, 300, read=lambda: FAKE_TOKEN, fetch=fetch)
        self.assertEqual(fetch.calls, 1)

    def test_read_cached_prefers_a_fresh_capture(self):
        pu.save_statusline(self.payload(), NOW, self.capture)
        view = pu.read_cached(self.cache, NOW + timedelta(minutes=1))
        self.assertEqual(view.windows[0].used, 23.5)
        self.assertIsNone(pu.read_cached(self.cache, NOW + timedelta(hours=1)))

    def test_box_note_names_the_source(self):
        pu.save_statusline(self.payload(), NOW, self.capture)
        view = pu.get_usage(NOW, self.cache, 300)
        self.assertIn("from Claude Code status line", cw._usage_note(view, NOW, 300))
        self.assertEqual(cw.usage_to_dict(view)["source"], pu.STATUSLINE_SOURCE)


class StatuslineAccountTests(StatuslineTests):
    """Each Claude account keeps its own capture; the reader only trusts the account the endpoint would query."""

    def work(self):
        return str(self.home / ".claude-work")

    def test_only_an_unset_variable_is_the_default(self):
        for value in (None, ""):
            self.assertIsNone(pu.account_key(value), value)
        self.assertEqual(pu.account_key(self.work()), self.work())
        # Any set value is its own sign-in to the CLI, even ~/.claude or a symlink to it.
        self.assertEqual(pu.account_key(str(self.home / ".claude")), str(self.home / ".claude"))
        link = self.home / ".claude-link"
        link.symlink_to(self.home / ".claude", target_is_directory=True)
        self.assertEqual(pu.account_key(str(link)), str(link))

    def test_the_default_home_maps_to_the_default_account(self):
        self.assertIsNone(pu.home_account(self.home / ".claude"))
        self.assertEqual(pu.home_account(Path(self.work())), self.work())

    def test_each_account_gets_its_own_file(self):
        default = pu.statusline_path(self.cache, None)
        work = pu.statusline_path(self.cache, self.work())
        self.assertEqual(default, self.dir / "usage.statusline.json")
        self.assertEqual(work.parent, self.dir)
        self.assertRegex(work.name, r"^usage\.statusline-claude-work-[0-9a-f]{8}\.json$")
        self.assertNotEqual(work, pu.statusline_path(self.cache, str(self.home / "x" / ".claude-work")))

    def test_two_accounts_write_separate_captures(self):
        work = pu.statusline_path(self.cache, self.work())
        pu.save_statusline(self.payload(), NOW, pu.statusline_path(self.cache, None), None)
        pu.save_statusline(
            self.payload(five_hour={"used_percentage": 90, "resets_at": (NOW + timedelta(hours=1)).timestamp()}),
            NOW,
            work,
            self.work(),
        )
        self.assertEqual(json.loads(work.read_text())["config_dir"], self.work())
        self.assertIsNone(json.loads(pu.statusline_path(self.cache, None).read_text())["config_dir"])
        self.assertEqual(json.loads(work.read_text())["rate_limits"]["five_hour"]["used_percentage"], 90)

    def test_default_reader_ignores_the_work_capture(self):
        pu.save_statusline(self.payload(), NOW, pu.statusline_path(self.cache, self.work()), self.work())
        fetch = mock.Mock(return_value=SAMPLE)
        view = pu.get_usage(NOW, self.cache, 300, read=lambda: FAKE_TOKEN, fetch=fetch)
        fetch.assert_called_once()
        self.assertIsNone(view.source)
        self.assertIsNone(pu.read_cached(self.cache, NOW) and pu.read_cached(self.cache, NOW).source)

    def test_work_reader_uses_only_the_work_capture(self):
        pu.save_statusline(self.payload(), NOW, pu.statusline_path(self.cache, None), None)
        fetch = mock.Mock(return_value=SAMPLE)
        with mock.patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": self.work()}):
            pu.get_usage(NOW, self.cache, 300, read=lambda: FAKE_TOKEN, fetch=fetch)
            fetch.assert_called_once()
            pu.save_statusline(
                self.payload(), NOW + timedelta(seconds=1), pu.statusline_path(self.cache, self.work()), self.work()
            )
            view = pu.read_cached(self.cache, NOW + timedelta(seconds=2))
        self.assertEqual(view.source, pu.STATUSLINE_SOURCE)

    def test_a_capture_recording_another_account_is_ignored(self):
        # A file moved or copied between names still names its own account.
        pu.save_statusline(self.payload(), NOW, self.capture, self.work())
        fetch = mock.Mock(return_value=SAMPLE)
        pu.get_usage(NOW, self.cache, 300, read=lambda: FAKE_TOKEN, fetch=fetch)
        fetch.assert_called_once()

    def test_config_dir_set_to_the_default_home_is_its_own_account(self):
        # The CLI treats CLAUDE_CONFIG_DIR=~/.claude as a separate sign-in, so its capture is not the default's.
        with mock.patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(self.home / ".claude")}):
            account = pu.current_account()
            self.assertEqual(account, str(self.home / ".claude"))
            pu.save_statusline(self.payload(), NOW, pu.statusline_path(self.cache, account), account)
        self.assertFalse(self.capture.exists())

    def test_run_statusline_files_by_the_inherited_account(self):
        import contextlib
        import io

        body = json.dumps(
            {
                "rate_limits": {
                    "five_hour": {
                        "used_percentage": 5,
                        "resets_at": (datetime.now(UTC) + timedelta(hours=1)).timestamp(),
                    }
                }
            }
        )
        for env in ({}, {"CLAUDE_CONFIG_DIR": self.work()}):
            with mock.patch.dict("os.environ", env), contextlib.redirect_stdout(io.StringIO()):
                cw.run_statusline(mock.Mock(usage_cache=self.cache), stdin=io.StringIO(body))
        self.assertTrue(self.capture.exists())
        self.assertTrue(pu.statusline_path(self.cache, self.work()).exists())


class StatuslineCommandTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self._tmp.name) / "usage.json"

    def tearDown(self):
        self._tmp.cleanup()

    def run_with(self, text):
        import contextlib
        import io

        args = mock.Mock(usage_cache=self.cache)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cw.run_statusline(args, stdin=io.StringIO(text))
        return code, out.getvalue()

    def test_saves_and_prints_session_and_week(self):
        now = datetime.now(UTC)
        body = {
            "rate_limits": {
                "five_hour": {"used_percentage": 23.5, "resets_at": (now + timedelta(hours=2)).timestamp()},
                "seven_day": {"used_percentage": 41.2, "resets_at": (now + timedelta(days=2)).timestamp()},
            }
        }
        code, out = self.run_with(json.dumps(body))
        self.assertEqual(code, 0)
        self.assertTrue(pu.statusline_path(self.cache).exists())
        plain = cw._ANSI.sub("", out)
        self.assertIn("S 24%", plain)
        self.assertIn("W 41%", plain)
        self.assertNotIn("#[", out)  # ANSI colour, not tmux codes

    def test_bad_input_exits_zero_and_writes_nothing(self):
        for text in ("", "not json", "[]", "null", '{"rate_limits": 5}'):
            code, out = self.run_with(text)
            self.assertEqual(code, 0)
            self.assertNotIn("Traceback", out)
        self.assertFalse(pu.statusline_path(self.cache).exists())

    def test_unwritable_cache_is_not_fatal(self):
        blocker = Path(self._tmp.name) / "file"
        blocker.write_text("x")
        self.cache = blocker / "usage.json"  # parent is a file: mkdir fails
        code, _ = self.run_with(json.dumps({"rate_limits": {"five_hour": {"used_percentage": 1, "resets_at": 9e9}}}))
        self.assertEqual(code, 0)


class BackoffTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self._tmp.name) / "usage.json"

    def tearDown(self):
        self._tmp.cleanup()

    def limited(self, now, retry_after=None):
        return pu.get_usage(
            now, self.cache, 300, read=lambda: FAKE_TOKEN, fetch=FakeFetch(error=pu.RateLimited(retry_after))
        )

    def saved(self):
        return json.loads(self.cache.read_text())

    def test_wait_starts_at_ten_minutes_doubles_then_caps_at_four_hours(self):
        waits = [pu.backoff_seconds(n, 300) for n in range(1, 10)]
        self.assertEqual(waits[:5], [600, 1200, 2400, 4800, 9600])
        self.assertEqual(pu.backoff_seconds(1, 900), 900)  # a longer interval is the floor
        self.assertEqual(waits[-1], 4 * 3600)
        self.assertEqual(pu.backoff_seconds(500, 300), 4 * 3600)  # no overflow games

    def test_retry_after_wins_only_when_larger(self):
        self.assertEqual(pu.backoff_seconds(1, 300, 900), 900)
        self.assertEqual(pu.backoff_seconds(3, 300, 100), 2400)
        self.assertEqual(pu.backoff_seconds(12, 300, 6 * 3600), 6 * 3600)  # server may exceed the cap

    def test_consecutive_429s_wait_longer_each_time(self):
        now = NOW
        for failures, wait in ((1, 600), (2, 1200), (3, 2400)):
            view = self.limited(now)
            record = self.saved()
            self.assertEqual(record["failures"], failures)
            blocked = datetime.fromisoformat(record["blocked_until"])
            self.assertEqual(blocked - now, timedelta(seconds=wait))
            self.assertIn("next try after", view.warning)
            self.assertEqual(view.backoff, wait)
            now = blocked  # the next real attempt is when the block ends
        self.assertIn("3 in a row", view.warning)
        self.assertIn("waiting 40m", view.warning)
        # While blocked, the view still says how long this wait is.
        blocked_view = pu.get_usage(
            now - timedelta(seconds=1), self.cache, 300, read=lambda: FAKE_TOKEN, fetch=FakeFetch(SAMPLE)
        )
        self.assertEqual(blocked_view.backoff, 2400)

    def test_first_429_has_no_streak_text(self):
        self.assertNotIn("in a row", self.limited(NOW).warning)

    def test_no_request_while_blocked(self):
        self.limited(NOW)
        fetch = FakeFetch(SAMPLE)
        pu.get_usage(NOW + timedelta(seconds=599), self.cache, 300, read=lambda: FAKE_TOKEN, fetch=fetch)
        self.assertEqual(fetch.calls, 0)

    def test_count_survives_a_restart(self):
        self.limited(NOW)
        self.limited(NOW + timedelta(seconds=600))
        # a new process only has the file
        self.assertEqual(self.saved()["failures"], 2)
        self.limited(NOW + timedelta(seconds=1800))
        self.assertEqual(self.saved()["failures"], 3)

    def test_success_resets_the_count(self):
        self.limited(NOW)
        later = NOW + timedelta(seconds=600)
        pu.get_usage(later, self.cache, 300, read=lambda: FAKE_TOKEN, fetch=FakeFetch(SAMPLE))
        self.assertEqual(self.saved()["failures"], 0)
        self.limited(later + timedelta(seconds=400))
        self.assertEqual(self.saved()["failures"], 1)

    def test_other_errors_wait_one_interval_and_keep_the_count(self):
        self.limited(NOW)
        self.limited(NOW + timedelta(seconds=600))
        later = NOW + timedelta(seconds=1800)
        pu.get_usage(later, self.cache, 300, read=lambda: FAKE_TOKEN, fetch=FakeFetch(error=pu.UsageError("boom")))
        record = self.saved()
        self.assertEqual(record["failures"], 2)
        self.assertEqual(datetime.fromisoformat(record["blocked_until"]) - later, timedelta(seconds=300))

    def test_old_cache_without_a_count_still_works(self):
        self.cache.write_text(json.dumps({"fetched_at": NOW.isoformat(), "data": SAMPLE, "blocked_until": None}))
        self.limited(NOW + timedelta(minutes=10))
        self.assertEqual(self.saved()["failures"], 1)

    def test_interval_below_the_minimum_is_raised(self):
        pu.get_usage(NOW, self.cache, 10, read=lambda: FAKE_TOKEN, fetch=FakeFetch(SAMPLE))
        fetch = FakeFetch(SAMPLE)
        pu.get_usage(NOW + timedelta(seconds=60), self.cache, 10, read=lambda: FAKE_TOKEN, fetch=fetch)
        self.assertEqual(fetch.calls, 0)

    def test_cli_clamps_usage_interval(self):
        seen = {}

        def fake_usage(now, cache, interval, *a, **k):
            seen["interval"] = interval
            return pu.UsageView(pu._EMPTY, None)

        with (
            mock.patch.object(cw.plan_usage, "get_usage", fake_usage),
            mock.patch.object(cw, "calibrate_session", return_value=None),
            mock.patch("sys.stdout", new_callable=__import__("io").StringIO),
        ):
            cw.main(["--usage-interval", "5", "--usage-only", "--no-auth", "--usage-cache", str(self.cache)])
        self.assertEqual(seen["interval"], 300)


if __name__ == "__main__":
    unittest.main()


class RetryAtTests(unittest.TestCase):
    def test_a_429_sets_retry_at_and_a_blocked_call_keeps_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "usage.json"
            now = datetime(2026, 12, 7, 8, 0, tzinfo=UTC)

            def limited(_token):
                raise pu.RateLimited(None)

            view = pu.get_usage(now, cache, 300, fetch=limited, read=lambda: "t")
            self.assertEqual(view.retry_at, now + timedelta(seconds=600))
            later = pu.get_usage(now + timedelta(seconds=60), cache, 300, fetch=limited, read=lambda: "t")
            self.assertEqual(later.retry_at, now + timedelta(seconds=600))
