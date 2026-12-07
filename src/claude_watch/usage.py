"""Plan usage (session and weekly limits) from Anthropic's OAuth usage endpoint. Stdlib only.

The token comes from where Claude Code stores its login: the macOS Keychain item, read with
`security` (which asks you to allow access), or on Linux the `.credentials.json` file in the
Claude config directory. It is kept in memory for one request. It is never printed, logged
or written to disk. Only the usage response is cached.

The endpoint is undocumented and rate limits aggressively, so results are cached and a
429 response backs off until the Retry-After time (or one interval if the header is missing).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_BETA = "oauth-2025-04-20"
# The CLI version the endpoint was observed with. Update it if the endpoint starts refusing requests.
USER_AGENT = "claude-code/2.1.290"
KEYCHAIN_SERVICE = "Claude Code-credentials"
DEFAULT_INTERVAL = 300  # seconds between real requests
DEFAULT_CACHE = Path.home() / ".cache" / "claude-watch" / "usage.json"
# This tool was called cache-watch before it was published; its cache lives here.
LEGACY_CACHE = Path.home() / ".cache" / "cache-watch" / "usage.json"


class UsageError(Exception):
    """Usage could not be read. The message is safe to show: it never contains the token."""


class RateLimited(UsageError):
    def __init__(self, retry_after: int | None):
        super().__init__("usage API rate limited (HTTP 429)")
        self.retry_after = retry_after


@dataclass(frozen=True)
class Window:
    label: str
    used: float | None  # percent of the window used, 0 to 100
    resets_at: datetime | None


@dataclass(frozen=True)
class UsageView:
    windows: tuple[Window, ...]
    fetched_at: datetime | None  # when the data was fetched, None if never
    warning: str | None = None


def _find_string(obj: object, key: str) -> str | None:
    """First non-empty string stored under `key` anywhere in a nested JSON structure."""
    if isinstance(obj, dict):
        value = obj.get(key)
        if isinstance(value, str) and value:
            return value
        for child in obj.values():
            found = _find_string(child, key)
            if found:
                return found
    elif isinstance(obj, list):
        for child in obj:
            found = _find_string(child, key)
            if found:
                return found
    return None


def read_credentials_file(config_dir: Path | None = None) -> str:
    """The OAuth access token from Claude Code's `.credentials.json` (its store off macOS).

    Looks in $CLAUDE_CONFIG_DIR, else ~/.claude. Never echoes the file's contents.
    """
    if config_dir is None:
        configured = os.environ.get("CLAUDE_CONFIG_DIR")
        config_dir = Path(configured).expanduser() if configured else Path.home() / ".claude"
    path = config_dir / ".credentials.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise UsageError(f"credentials file {path} not found or not readable; sign in with `claude`") from None
    except json.JSONDecodeError:
        raise UsageError("credentials file is not in the expected format") from None
    oauth = payload.get("claudeAiOauth") if isinstance(payload, dict) else None
    token = _find_string(oauth, "accessToken")
    if not token:
        raise UsageError("no access token in the credentials file")
    return token


def read_token(
    service: str = KEYCHAIN_SERVICE,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    """The OAuth access token: from the Keychain on macOS, from the credentials file elsewhere.

    Never echoes the stored contents.
    """
    if sys.platform != "darwin":
        return read_credentials_file()
    if runner is subprocess.run and shutil.which("security") is None:
        raise UsageError("could not run `security` to read the Keychain")
    try:
        result = runner(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        raise UsageError("could not run `security` to read the Keychain") from None
    if result.returncode != 0:
        raise UsageError(f"Keychain item '{service}' not found, or access was not allowed")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError, TypeError:
        raise UsageError("Keychain item is not in the expected format") from None
    token = _find_string(payload, "accessToken")
    if not token:
        raise UsageError("no access token in the Keychain item")
    return token


def _retry_after(headers: object) -> int | None:
    value = headers.get("Retry-After") if headers is not None and hasattr(headers, "get") else None
    return int(value) if isinstance(value, str) and value.strip().isdigit() else None


def fetch_usage(token: str, opener: Callable[..., object] = urllib.request.urlopen) -> dict:
    """One GET to the usage endpoint. Raises RateLimited on 429, UsageError on anything else."""
    request = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": USAGE_BETA,
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    try:
        with opener(request, timeout=20) as response:  # type: ignore[operator]
            body = response.read()
    except urllib.error.HTTPError as error:
        if error.code == 429:
            raise RateLimited(_retry_after(error.headers)) from None
        raise UsageError(f"usage API returned HTTP {error.code}") from None
    except urllib.error.URLError, OSError:
        raise UsageError("could not reach the usage API") from None
    try:
        data = json.loads(body)
    except json.JSONDecodeError, TypeError:
        raise UsageError("usage API returned something unexpected") from None
    if not isinstance(data, dict):
        raise UsageError("usage API returned something unexpected")
    return data


def _percent(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _reset_time(value: object) -> datetime | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=UTC)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
        except ValueError:
            return None
    return None


def parse_usage(data: dict) -> tuple[Window, ...]:
    """Session (five_hour) and weekly (seven_day) windows. Missing fields become None."""
    windows = []
    for key, label in (("five_hour", "Session"), ("seven_day", "Week")):
        block = data.get(key)
        if not isinstance(block, dict):
            windows.append(Window(label, None, None))
            continue
        resets = block.get("resets_at", block.get("reset_at"))
        windows.append(Window(label, _percent(block.get("utilization")), _reset_time(resets)))
    # The weekly limit for one model shows up as a "weekly_scoped" entry in `limits`.
    for limit in data.get("limits") or []:
        scope = limit.get("scope") if isinstance(limit, dict) else None
        model = scope.get("model") if isinstance(scope, dict) else None
        if (
            isinstance(limit, dict)
            and limit.get("kind") == "weekly_scoped"
            and isinstance(model, dict)
            and model.get("display_name") == "Fable"
        ):
            windows.append(Window("Fable", _percent(limit.get("percent")), _reset_time(limit.get("resets_at"))))
            break
    return tuple(windows)


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        return None


def _load_cache(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def migrate_legacy_cache(cache: Path = DEFAULT_CACHE, legacy: Path = LEGACY_CACHE) -> None:
    """One-time copy of the old cache-watch usage.json, so an upgrade keeps its numbers and back-off.

    Only when the new file is missing; never overwrites. Best effort: a failure just means a fresh fetch.
    """
    if cache.exists() or not legacy.is_file():
        return
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(legacy, cache)
    except OSError:
        pass


def _save_cache(path: Path, record: dict) -> None:
    """Write the cache atomically. The record holds usage numbers and times, never a token."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(record, indent=2), encoding="utf-8")
    temporary.replace(path)


def _clock(moment: datetime) -> str:
    return moment.astimezone().strftime("%H:%M")


def read_cached(cache: Path = DEFAULT_CACHE) -> UsageView | None:
    """The last saved usage numbers and nothing else: no network, no Keychain, no back-off bookkeeping.

    For callers that must be fast and silent (the --tmux status line). None when nothing is cached.
    """
    if cache == DEFAULT_CACHE:
        migrate_legacy_cache(cache, LEGACY_CACHE)
    record = _load_cache(cache)
    saved = record.get("data") if isinstance(record.get("data"), dict) else None
    if saved is None:
        return None
    return UsageView(parse_usage(saved), _parse_iso(record.get("fetched_at")))


def get_usage(
    now: datetime,
    cache: Path = DEFAULT_CACHE,
    interval: int = DEFAULT_INTERVAL,
    read: Callable[[], str] = read_token,
    fetch: Callable[[str], dict] = fetch_usage,
) -> UsageView:
    """Usage from the cache when it is fresh, otherwise from the endpoint.

    Any failure keeps the last good numbers on screen with a WARNING. A 429 or any other
    failure also blocks new requests until the back-off time, so repeated refreshes never
    hammer the endpoint or the Keychain.
    """
    if cache == DEFAULT_CACHE:
        migrate_legacy_cache(cache, LEGACY_CACHE)
    record = _load_cache(cache)
    fetched_at = _parse_iso(record.get("fetched_at"))
    blocked_until = _parse_iso(record.get("blocked_until"))
    saved = record.get("data") if isinstance(record.get("data"), dict) else None
    last_good = parse_usage(saved) if saved is not None else None
    empty = tuple(Window(label, None, None) for label in ("Session", "Week"))

    if fetched_at is not None and now - fetched_at < timedelta(seconds=interval):
        return UsageView(last_good or empty, fetched_at)

    if blocked_until is not None and now < blocked_until:
        warning = f"WARNING: usage not refreshed; next try after {_clock(blocked_until)}"
        return UsageView(last_good or empty, fetched_at, warning)

    try:
        data = fetch(read())
    except RateLimited as error:
        retry = now + timedelta(seconds=error.retry_after or interval)
        _save_cache(cache, {**record, "blocked_until": retry.isoformat()})
        shown = f"showing data from {_clock(fetched_at)}" if fetched_at else "no earlier data"
        warning = f"WARNING: {error}; {shown}; next try after {_clock(retry)}"
        return UsageView(last_good or empty, fetched_at, warning)
    except UsageError as error:
        retry = now + timedelta(seconds=interval)
        _save_cache(cache, {**record, "blocked_until": retry.isoformat()})
        warning = f"WARNING: {error}; next try after {_clock(retry)}"
        return UsageView(last_good or empty, fetched_at, warning)

    _save_cache(cache, {"fetched_at": now.isoformat(), "data": data, "blocked_until": None})
    return UsageView(parse_usage(data), now)
