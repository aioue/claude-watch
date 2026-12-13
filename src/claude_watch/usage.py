"""Plan usage (session and weekly limits) from Anthropic's OAuth usage endpoint. Stdlib only.

The token comes from where Claude Code stores its login: the macOS Keychain item, read with
`security` (which asks you to allow access), or on Linux the `.credentials.json` file in the
Claude config directory. It is kept in memory for one request. It is never printed, logged
or written to disk. Only the usage response is cached.

The endpoint is undocumented and rate limits aggressively, so results are cached and a
429 response backs off exponentially: one interval, then double for each further 429 in a row up to
4 hours, or the Retry-After time when that is longer. The failure count is saved with the cache, so a
restart keeps the back-off, and one successful fetch resets it.
Claude Code's own status line also reports the same limits (`claude-watch --statusline` saves
them); a recent capture is used instead of asking the endpoint at all.

Every signed-in Claude home is its own account: each has its own token, its own cache file (see
usage_cache_path) and so its own interval and back-off. The endpoint is asked about each at most once
per interval.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from . import auth as claude_auth

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_BETA = "oauth-2025-04-20"
# Sent when the installed Claude Code's version cannot be found (see user_agent). Reports say the endpoint gives
# clients without a claude-code/<version> User-Agent a much stricter rate limit, so the real version is sent.
USER_AGENT = "claude-code/2.1.290"
_VERSION = re.compile(r"\d+\.\d+\.\d+")
_version_from_cli: str | None = None  # `claude --version`, asked once per process and only when the path says nothing


def claude_version(runner: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str | None:
    """The installed Claude Code's version, e.g. "2.1.346", or None.

    The native installer links `claude` to .../versions/<version>, so the link names it at no cost and follows an
    upgrade at once. Other installs (npm, Homebrew) fall back to `claude --version`, run once per process.
    """
    global _version_from_cli
    path = shutil.which("claude")
    if path is None:
        return None
    named = _VERSION.fullmatch(Path(path).resolve().name)
    if named:
        return named.group(0)
    if _version_from_cli is None:
        try:
            result = runner([path, "--version"], capture_output=True, text=True, timeout=10, check=False)
            found = _VERSION.search(result.stdout or "") if result.returncode == 0 else None
        except OSError, subprocess.TimeoutExpired:
            found = None
        _version_from_cli = found.group(0) if found else ""
    return _version_from_cli or None


def user_agent() -> str:
    """claude-code/<the installed Claude Code's version>, as Claude Code itself sends; USER_AGENT when unknown."""
    version = claude_version()
    return f"claude-code/{version}" if version else USER_AGENT


KEYCHAIN_SERVICE = "Claude Code-credentials"
DEFAULT_INTERVAL = 600  # seconds between real requests: the endpoint 429s at one request per 5 minutes now and then
# Never poll faster than this, whatever --usage-interval or the saved setting says: the endpoint is undocumented and
# rate limits hard, and a 429 can last hours. Slower is allowed.
MIN_INTERVAL = 300
# After consecutive 429s the wait doubles (interval, 2x, 4x ...) up to this cap, so a long limit is not
# probed every five minutes. A larger Retry-After from the server still wins.
MAX_BACKOFF = 4 * 3600
# The first wait after a 429, doubled from there: at least this, or one interval when that is longer. The
# endpoint keeps refusing for a while after a 429, so asking again after one 5-minute interval mostly earns another.
BACKOFF_BASE = 600
# A 429 wait this long or longer means the polling is too eager for the endpoint: --watch offers a longer interval.
LONG_BACKOFF = 3600
DEFAULT_CACHE = Path.home() / ".cache" / "claude-watch" / "usage.json"
# Plan limits Claude Code hands to the statusLine command (`claude-watch --statusline`), saved beside the cache
# as <cache stem>.statusline.json, or <cache stem>.statusline-<account>.json for a non-default Claude home.
# A capture older than this is ignored: the status line only runs while Claude Code is busy, so after a quiet
# spell the numbers are stale and the endpoint is asked again.
STATUSLINE_MAX_AGE = 600  # seconds
STATUSLINE_SOURCE = "from Claude Code status line"
# The status line's `rate_limits` key for each window it carries, and the label the Plan usage box shows.
# It has no per-model weekly window, so Fable (and any other scoped limit) only ever comes from the endpoint.
STATUSLINE_WINDOWS = (("five_hour", "Session"), ("seven_day", "Week"))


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
    fetched_at: datetime | None  # when the data was fetched (or captured), None if never
    warning: str | None = None
    source: str | None = None  # where the numbers came from when not the endpoint, for the box note
    retry_at: datetime | None = None  # set while backing off after a failure: the next fetch waits until then
    backoff: int | None = None  # seconds of the current wait when it follows a 429, None otherwise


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


def keychain_service(config_dir: str | None) -> str:
    """The Keychain service Claude Code stores a CLAUDE_CONFIG_DIR's sign-in under.

    Unset or empty is the default login, "Claude Code-credentials". Any other value gets
    "Claude Code-credentials-" plus the first 8 hex digits of the SHA-256 of that string, NFC-normalised
    and otherwise exactly as set: not ~-expanded, not resolved, no trailing slash added or removed
    (~/.claude-x and ~/.claude-x/ are different items). Checked against the items of two signed-in homes.
    """
    if not config_dir:
        return KEYCHAIN_SERVICE
    digest = hashlib.sha256(unicodedata.normalize("NFC", config_dir).encode("utf-8")).hexdigest()[:8]
    return f"{KEYCHAIN_SERVICE}-{digest}"


_FROM_ENV = object()  # read_token / get_usage: take the account from CLAUDE_CONFIG_DIR


def read_token(
    service: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    config_dir: str | None | object = _FROM_ENV,
) -> str:
    """The OAuth access token: from the Keychain on macOS, from the credentials file elsewhere.

    `config_dir` is the account, as CLAUDE_CONFIG_DIR would be set for it (None for the default login);
    left out, it is this process's CLAUDE_CONFIG_DIR. On macOS the item is that account's (see
    keychain_service), never the default login's as a fallback. Never echoes the stored contents.
    """
    if config_dir is _FROM_ENV:
        config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    config_dir = cast(str | None, config_dir)
    if sys.platform != "darwin":
        return read_credentials_file(Path(config_dir).expanduser() if config_dir else Path.home() / ".claude")
    if runner is subprocess.run and shutil.which("security") is None:
        raise UsageError("could not run `security` to read the Keychain")
    if service is None:
        service = keychain_service(config_dir)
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
        account = account_key(config_dir)
        home = Path(account) if account else claude_auth.DEFAULT_CONFIG
        raise UsageError(
            f"Keychain item '{service}' for {claude_auth.tilde(home)} not found, or access was not allowed; "
            f"sign in with `{claude_auth.login_command(home)}`"
        )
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
            "User-Agent": user_agent(),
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


_EMPTY = tuple(Window(label, None, None) for label in ("Session", "Week"))


def _save_cache(path: Path, record: dict) -> None:
    """Write the cache atomically. The record holds usage numbers and times, never a token."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(record, indent=2), encoding="utf-8")
    temporary.replace(path)


def _clock(moment: datetime) -> str:
    return moment.astimezone().strftime("%H:%M")


def read_cached(cache: Path = DEFAULT_CACHE, now: datetime | None = None) -> UsageView | None:
    """The last saved usage numbers and nothing else: no network, no Keychain, no back-off bookkeeping.

    For callers that must be fast and silent (the --tmux status line). None when nothing is cached.
    A recent status-line capture beats older endpoint numbers here too.
    """
    record = _load_cache(usage_cache_path(cache, current_account()))
    saved = record.get("data") if isinstance(record.get("data"), dict) else None
    base = parse_usage(saved) if saved is not None else _EMPTY
    view = _prefer_statusline(record, base, now or datetime.now(UTC), cache, STATUSLINE_MAX_AGE)
    if view is not None:
        return view
    if saved is None:
        return None
    return UsageView(base, _parse_iso(record.get("fetched_at")))


def account_key(config_dir: str | None) -> str | None:
    """Which Claude sign-in a CLAUDE_CONFIG_DIR value means: None for the default, else the literal path.

    Only an unset or empty variable is the default. The CLI keys its Keychain item on the literal string, so
    any set value is its own sign-in, even ~/.claude or a symlink to it: `CLAUDE_CONFIG_DIR=~/.claude-aioue`
    asks to log in although ~/.claude points there. So ~ is expanded but the path is never resolved.
    """
    if not config_dir:
        return None
    return str(Path(config_dir).expanduser())


def home_account(home: Path) -> str | None:
    """The account sessions in a discovered home write under: ~/.claude runs with the variable unset."""
    return None if home.expanduser() == Path.home() / ".claude" else account_key(str(home))


def current_account() -> str | None:
    """The account this process's environment points at: the one the endpoint fetch would query."""
    return account_key(os.environ.get("CLAUDE_CONFIG_DIR"))


def _account_slug(account: str) -> str:
    """A file-name part for a non-default account: a short readable name plus a hash of the literal path,
    so ~/.claude-work and ~/x/.claude-work differ."""
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(account).name).strip("-")[:24]
    digest = hashlib.sha256(account.encode("utf-8")).hexdigest()[:8]
    return f"{name}-{digest}" if name else digest


def statusline_path(cache: Path, account: str | None = None) -> Path:
    """Where one account's status-line capture lives: next to the usage cache and named from its stem.

    Two --usage-cache names in one directory never share a capture, and each account gets its own file.
    """
    if account is None:
        return cache.with_name(f"{cache.stem}.statusline.json")
    return cache.with_name(f"{cache.stem}.statusline-{_account_slug(account)}.json")


def usage_cache_path(cache: Path, account: str | None = None) -> Path:
    """Where one account's endpoint data and back-off live: `cache` itself for the default account,
    <stem>-<account>.json beside it for any other, so no account's numbers or 429s are ever another's."""
    if account is None:
        return cache
    return cache.with_name(f"{cache.stem}-{_account_slug(account)}{cache.suffix}")


def save_statusline(payload: object, now: datetime, path: Path, account: str | None = None) -> bool:
    """Save the plan limits from one status-line JSON payload. False (nothing written) when it carries none.

    `rate_limits` is absent for API-key users and before the session's first response, and each window
    can be missing alone. The record names the account (see account_key) that produced it.
    Only well-formed windows (percent 0 or more, reset in epoch seconds) are kept.
    """
    limits = payload.get("rate_limits") if isinstance(payload, dict) else None
    if not isinstance(limits, dict):
        return False
    kept = {}
    for key, _label in STATUSLINE_WINDOWS:
        block = limits.get(key)
        if not isinstance(block, dict):
            continue
        used, resets = _percent(block.get("used_percentage")), block.get("resets_at")
        if used is None or isinstance(resets, bool) or not isinstance(resets, (int, float)):
            continue
        kept[key] = {"used_percentage": used, "resets_at": resets}
    if not kept:
        return False
    _save_cache(path, {"captured_at": now.isoformat(), "config_dir": account, "rate_limits": kept})
    return True


def _read_statusline(
    path: Path, now: datetime, max_age: int, account: str | None = None
) -> tuple[datetime, dict[str, Window]] | None:
    """(captured_at, {label: Window}) from a recent capture, or None when there is none worth using.

    Windows whose reset time has passed are dropped (Claude Code drops them too): their percent belongs to
    the previous window. None when the capture is for another account, older than max_age, from the future,
    or has no live window.
    """
    record = _load_cache(path)
    captured = _parse_iso(record.get("captured_at"))
    limits = record.get("rate_limits")
    if (
        record.get("config_dir") != account
        or captured is None
        or not isinstance(limits, dict)
        or not timedelta(0) <= now - captured < timedelta(seconds=max_age)
    ):
        return None
    windows = {}
    for key, label in STATUSLINE_WINDOWS:
        block = limits.get(key)
        if not isinstance(block, dict):
            continue
        used, resets = _percent(block.get("used_percentage")), _reset_time(block.get("resets_at"))
        if used is not None and resets is not None and resets > now:
            windows[label] = Window(label, used, resets)
    return (captured, windows) if windows else None


def _overlay(base: tuple[Window, ...], captured: dict[str, Window]) -> tuple[Window, ...]:
    """`base` windows with the captured ones swapped in by label; windows the capture lacks stay as they were."""
    return tuple(captured.get(window.label, window) for window in base)


def _prefer_statusline(
    record: dict,
    base: tuple[Window, ...],
    now: datetime,
    cache: Path,
    max_age: int,
    account: str | None | object = _FROM_ENV,
) -> UsageView | None:
    """A view built from the account's status-line capture when it is newer than its endpoint data, else None."""
    if account is _FROM_ENV:
        account = current_account()
    account = cast(str | None, account)
    found = _read_statusline(statusline_path(cache, account), now, max_age, account)
    if found is None:
        return None
    captured_at, windows = found
    fetched_at = _parse_iso(record.get("fetched_at"))
    if fetched_at is not None and fetched_at >= captured_at:
        return None
    return UsageView(_overlay(base, windows), captured_at, source=STATUSLINE_SOURCE)


@dataclass(frozen=True)
class AccountUsage:
    """Plan usage for a Claude home other than this process's own account (see current_account)."""

    home: Path
    view: UsageView


def home_config_dir(home: Path) -> str | None:
    """CLAUDE_CONFIG_DIR as Claude Code is run for a discovered home: unset for ~/.claude, else its path.

    The same string `claude auth status` is run with (see auth.read_login), so the Keychain item matches.
    """
    return None if home.expanduser() == Path.home() / ".claude" else str(home)


def other_accounts(
    homes: list[Path],
    cache: Path = DEFAULT_CACHE,
    now: datetime | None = None,
    interval: int = DEFAULT_INTERVAL,
    read: Callable[[str | None], str] | None = None,
    fetch: Callable[[str], dict] | None = None,
) -> list[AccountUsage]:
    """Usage for every home in `homes` except this process's own account, in `homes` order.

    Each account goes through get_usage on its own: its status-line capture when that is fresh, else its
    own cache, else one request with its own token, with its own back-off. Pass only signed-in homes: a
    home with no sign-in would show a Keychain or HTTP warning every interval. `read` takes the account's
    CLAUDE_CONFIG_DIR value. Accounts that need a request are fetched concurrently.
    """
    now = now or datetime.now(UTC)
    endpoint = current_account()
    wanted: list[tuple[Path, str | None]] = []
    seen = {endpoint}
    for home in homes:
        account = home_account(home)
        if account in seen:
            continue
        seen.add(account)
        wanted.append((home, home_config_dir(home)))
    if not wanted:
        return []
    reader = read or (lambda config_dir: read_token(config_dir=config_dir))
    fetcher = fetch or fetch_usage

    def one(item: tuple[Path, str | None]) -> AccountUsage:
        home, config_dir = item
        view = get_usage(now, cache, interval, read=lambda: reader(config_dir), fetch=fetcher, config_dir=config_dir)
        return AccountUsage(home, view)

    if len(wanted) == 1:
        return [one(wanted[0])]
    with ThreadPoolExecutor(max_workers=len(wanted)) as pool:
        return list(pool.map(one, wanted))


def backoff_seconds(failures: int, interval: int, retry_after: int | None = None) -> int:
    """Seconds to wait after the `failures`-th 429 in a row: BACKOFF_BASE (or the interval, when longer) doubled
    per failure, capped, or Retry-After if larger."""
    doubled = max(interval, BACKOFF_BASE) * 2 ** min(max(failures - 1, 0), 16)  # the min() only keeps it small
    return max(min(doubled, max(MAX_BACKOFF, interval)), retry_after or 0)


def _format_wait(seconds: int) -> str:
    minutes = max(round(seconds / 60), 1)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def get_usage(
    now: datetime,
    cache: Path = DEFAULT_CACHE,
    interval: int = DEFAULT_INTERVAL,
    read: Callable[[], str] | None = None,
    fetch: Callable[[str], dict] | None = None,
    config_dir: str | None | object = _FROM_ENV,
) -> UsageView:
    """One account's usage from a recent status-line capture, else its cache when fresh, else the endpoint.

    `config_dir` names the account as CLAUDE_CONFIG_DIR would (None: the default login); left out, it is this
    process's own. `cache` is the base name: the account's own file is usage_cache_path(cache, account).
    Any failure keeps the last good numbers on screen with a WARNING. A 429 or any other
    failure also blocks new requests until the back-off time, so repeated refreshes never
    hammer the endpoint or the Keychain. Consecutive 429s double the wait (see backoff_seconds);
    other failures wait one interval and leave the 429 count alone.
    """
    if config_dir is _FROM_ENV:
        config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    config_dir = cast(str | None, config_dir)
    account = account_key(config_dir)
    read = read or (lambda: read_token(config_dir=config_dir))
    fetch = fetch or fetch_usage
    statusline_cache = cache
    cache = usage_cache_path(cache, account)
    interval = max(interval, MIN_INTERVAL)
    record = _load_cache(cache)
    fetched_at = _parse_iso(record.get("fetched_at"))
    blocked_until = _parse_iso(record.get("blocked_until"))
    failures = record.get("failures") if isinstance(record.get("failures"), int) else 0
    saved = record.get("data") if isinstance(record.get("data"), dict) else None
    last_good = parse_usage(saved) if saved is not None else None
    empty = _EMPTY

    # Claude Code's status line already knows the plan limits: when it reported more recently than the last
    # fetch, use that and skip the endpoint (and the Keychain read) altogether. A back-off does not matter then.
    view = _prefer_statusline(record, last_good or empty, now, statusline_cache, STATUSLINE_MAX_AGE, account)
    if view is not None:
        return view

    if fetched_at is not None and now - fetched_at < timedelta(seconds=interval):
        return UsageView(last_good or empty, fetched_at)

    if blocked_until is not None and now < blocked_until:
        warning = f"WARNING: usage not refreshed; next try after {_clock(blocked_until)}"
        backoff = record.get("backoff") if failures > 0 and isinstance(record.get("backoff"), int) else None
        return UsageView(last_good or empty, fetched_at, warning, retry_at=blocked_until, backoff=backoff)

    try:
        data = fetch(read())
    except RateLimited as error:
        failures = max(failures, 0) + 1
        wait = backoff_seconds(failures, interval, error.retry_after)
        retry = now + timedelta(seconds=wait)
        _save_cache(cache, {**record, "blocked_until": retry.isoformat(), "failures": failures, "backoff": wait})
        shown = f"showing data from {_clock(fetched_at)}" if fetched_at else "no earlier data"
        streak = f"{failures} in a row, " if failures > 1 else ""
        warning = f"WARNING: {error}; {shown}; {streak}waiting {_format_wait(wait)}, next try after {_clock(retry)}"
        return UsageView(last_good or empty, fetched_at, warning, retry_at=retry, backoff=wait)
    except UsageError as error:
        retry = now + timedelta(seconds=interval)
        _save_cache(cache, {**record, "blocked_until": retry.isoformat()})
        warning = f"WARNING: {error}; next try after {_clock(retry)}"
        return UsageView(last_good or empty, fetched_at, warning, retry_at=retry)

    _save_cache(cache, {"fetched_at": now.isoformat(), "data": data, "blocked_until": None, "failures": 0})
    return UsageView(parse_usage(data), now)
