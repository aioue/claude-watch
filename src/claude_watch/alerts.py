"""Desktop alerts for claude-watch (stdlib only; macOS and Linux).

Two alerts, each fired once:
- expiry: a warm cache that is expensive to re-warm is about to expire;
- ttl drop: a session's cache TTL fell from 1h to 5m (Claude Code reportedly downgrades
  subscription sessions to 5m once they draw on usage credits).

The Alerter is agnostic about which sessions it is given; the caller filters.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

# Remembered keys older than this are dropped so a long watch session does not grow without bound.
PRUNE_AFTER = timedelta(hours=2)

# Title/message arrive as argv items, never spliced into the script text, so quotes or
# backslashes in a session title cannot inject AppleScript.
_APPLESCRIPT = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"


def _notify_command(title: str, message: str) -> list[str] | None:
    """The command that shows a notification here, or None when this system has no way to."""
    if sys.platform == "darwin":
        return ["osascript", "-e", _APPLESCRIPT, "--", title, message]
    if shutil.which("notify-send"):
        # "--" so a title that starts with "-" is not read as an option.
        return ["notify-send", "--app-name=claude-watch", "--", title, message]
    return None


def notify(title: str, message: str) -> bool:
    """Show a desktop notification: osascript on macOS, notify-send elsewhere. False when it cannot."""
    command = _notify_command(title, message)
    if command is None:
        return False
    try:
        r = subprocess.run(command, capture_output=True, timeout=5, check=False)
    except OSError, subprocess.SubprocessError:
        return False
    return r.returncode == 0


@dataclass(frozen=True)
class Alert:
    key: str  # dedupe key
    title: str
    message: str


@dataclass(frozen=True)
class RowInfo:
    session_id: str
    title: str
    project: str
    expires_at: datetime
    warm: bool
    recache_tokens: int
    recache_percent: float | None
    ttl_seconds: int
    previous_ttl_seconds: int | None = None


def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{round(n / 1000)}k"
    return str(n)


def _fmt_remaining(seconds: float) -> str:
    m = int(seconds // 60)
    return f"{m}m" if m >= 1 else f"{int(seconds)}s"


class Alerter:
    def __init__(
        self,
        minutes_before: float = 5,
        min_percent: float = 1.0,
        min_tokens: int = 50_000,
        send: Callable[[str, str], bool] = notify,
    ):
        self.minutes_before = minutes_before
        self.min_percent = min_percent
        self.min_tokens = min_tokens
        self.send = send
        self._seen: dict[str, datetime] = {}  # key -> when first fired

    def _significant(self, r: RowInfo) -> bool:
        if r.recache_percent is not None:
            return r.recache_percent >= self.min_percent
        return r.recache_tokens >= self.min_tokens

    def _label(self, r: RowInfo) -> str:
        return f'"{r.title}" ({r.project})'

    def check(self, rows: list[RowInfo], now: datetime) -> list[Alert]:
        """Return alerts not yet fired, sending each one."""
        cutoff = now - PRUNE_AFTER
        self._seen = {k: t for k, t in self._seen.items() if t > cutoff}

        out: list[Alert] = []
        for r in rows:
            remaining = (r.expires_at - now).total_seconds()
            if r.warm and 0 < remaining <= self.minutes_before * 60 and self._significant(r):
                cost = (
                    f"{r.recache_percent:.1f}% of session"
                    if r.recache_percent is not None
                    else f"{_fmt_tokens(r.recache_tokens)} tokens"
                )
                out.append(
                    Alert(
                        key=f"expiry:{r.session_id}:{r.expires_at.isoformat()}",
                        title="Cache expiring",
                        message=f"{self._label(r)} cache expires in {_fmt_remaining(remaining)} — re-warming ≈{cost}",
                    )
                )
            if r.ttl_seconds == 300 and r.previous_ttl_seconds == 3600:
                out.append(
                    Alert(
                        key=f"ttl:{r.session_id}:{r.expires_at.isoformat()}",
                        title="Cache TTL dropped to 5m",
                        message=f"{self._label(r)} cache now expires after 5 minutes instead of 1 hour"
                        " (likely drawing on usage credits)",
                    )
                )

        fresh: list[Alert] = []
        for a in out:
            if a.key in self._seen:
                continue
            self._seen[a.key] = now
            fresh.append(a)
            self.send(a.title, a.message)
        return fresh
