"""Claude sign-in status for each Claude home, from `claude auth status`. Stdlib only.

`claude auth status --json` reports whether a home is logged in and when its sign-in
ends (`loginExpiresAt`), without this script touching the Keychain or any token. Each
home is a config directory (the parent of its `projects` folder); the CLI is pointed at
it with CLAUDE_CONFIG_DIR, except for ~/.claude, which must run with the variable unset:
setting it, even to the default path, makes the CLI look under a different Keychain item.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_CONFIG = Path.home() / ".claude"
# Plan tiers as the CLI names them, shown the way the app's settings page does.
PLAN_NAMES = {"max_5x": "Max 5x", "max_20x": "Max 20x", "pro": "Pro", "max": "Max", "team": "Team"}


@dataclass(frozen=True)
class Login:
    home: Path  # the Claude config directory, e.g. ~/.claude
    logged_in: bool
    email: str = ""
    plan: str = ""
    expires_at: datetime | None = None
    error: str = ""  # set when the status could not be read at all
    expired: bool = False  # logged in once, but the sign-in has lapsed (the JSON status gives no email then)


def _plan(data: dict) -> str:
    tier = data.get("planTier") or data.get("subscriptionType") or ""
    return PLAN_NAMES.get(tier, tier.replace("_", " ").title()) if isinstance(tier, str) else ""


def _expiry(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


_TEXT_LOGIN = re.compile(r"^\s*Login:\s*(.*?)\s*$", re.MULTILINE)
_TEXT_EMAIL = re.compile(r"^\s*Email:\s*(\S+)\s*$", re.MULTILINE)


def _expired_status(claude: str, env: dict, runner: Callable[..., subprocess.CompletedProcess]) -> tuple[bool, str]:
    """(expired, email) from `claude auth status --text`, for a home the JSON status calls logged out.

    The JSON status says only `loggedIn: false` for an expired login, with no email, but the text
    form prints `Login: Expired — log in again` and `Email: <address>`. Either line may be missing,
    and any failure reads as "not expired, no email" so the home just shows as not logged in.
    """
    try:
        result = runner(
            [claude, "auth", "status", "--text"], capture_output=True, text=True, timeout=20, check=False, env=env
        )
        text = result.stdout if isinstance(result.stdout, str) else ""
    except OSError, subprocess.TimeoutExpired:
        return False, ""
    state = _TEXT_LOGIN.search(text)
    email = _TEXT_EMAIL.search(text)
    expired = bool(state and state.group(1).lower().startswith("expired"))
    return expired, email.group(1) if email else ""


def read_login(home: Path, runner: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> Login:
    """Sign-in status for one home. Failures come back as a Login with `error` set."""
    claude = shutil.which("claude")
    if claude is None:
        return Login(home, False, error="`claude` not on PATH")
    env = dict(os.environ)
    env.pop("CLAUDE_CONFIG_DIR", None)
    if home.expanduser().resolve() != DEFAULT_CONFIG.resolve():
        env["CLAUDE_CONFIG_DIR"] = str(home)
    try:
        result = runner(
            [claude, "auth", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=env,
        )
        data = json.loads(result.stdout)
    except OSError, subprocess.TimeoutExpired:
        return Login(home, False, error="`claude auth status` did not finish")
    except json.JSONDecodeError, TypeError:
        return Login(home, False, error="`claude auth status` returned something unexpected")
    if not isinstance(data, dict):
        return Login(home, False, error="`claude auth status` returned something unexpected")
    email = data.get("email") if isinstance(data.get("email"), str) else ""
    logged_in = data.get("loggedIn") is True
    expired = False
    if not logged_in:
        expired, text_email = _expired_status(claude, env, runner)
        email = email or text_email
    return Login(
        home,
        logged_in,
        email=email,
        expired=expired,
        plan=_plan(data),
        expires_at=_expiry(data.get("loginExpiresAt")),
    )


def config_homes(projects_dirs: list[Path]) -> list[Path]:
    """Config directories for the scanned projects folders, in order, without repeats.

    Repeats are matched by real path: ~/.claude can be a symlink to another home, and
    asking the CLI about both would show one sign-in twice, or the second as logged out
    (the CLI keys its Keychain item on the CLAUDE_CONFIG_DIR string, not the real path).
    The first spelling wins, so ~/.claude (listed first by default) keeps its plain name.
    """
    homes: list[Path] = []
    real: set[Path] = set()
    for projects in projects_dirs:
        home = projects.parent
        if home.is_dir() and home.resolve() not in real:
            homes.append(home)
            real.add(home.resolve())
    return homes


def read_logins(homes: list[Path], runner: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> list[Login]:
    """read_login for every home, concurrently (each call is a ~0.4 s CLI start), in the order given."""
    if not homes:
        return []
    with ThreadPoolExecutor(max_workers=len(homes)) as pool:
        return list(pool.map(lambda home: read_login(home, runner), homes))


def discover_homes() -> list[Path]:
    """~/.claude plus every ~/.claude-* directory that holds a login or sessions, without repeats.

    Only directories count: ~/.claude.json and its backups sit beside the homes and are files. A
    directory qualifies by having `.claude.json` or `projects/`. Repeats are matched by real path
    (~/.claude can be a symlink to ~/.claude-work) and the first spelling wins, so ~/.claude keeps its name.
    """
    home = Path.home()
    candidates = [home / ".claude"] + sorted(home.glob(".claude-*"))
    found: list[Path] = []
    real: set[Path] = set()
    for path in candidates:
        if not path.is_dir():
            continue
        if path != home / ".claude" and not ((path / ".claude.json").exists() or (path / "projects").is_dir()):
            continue
        if path.resolve() not in real:
            found.append(path)
            real.add(path.resolve())
    return found


def login_command(home: Path) -> str:
    """The command that signs this home in, as gh prints `gh auth login`."""
    if home.expanduser().resolve() == DEFAULT_CONFIG.resolve():
        return "claude auth login"
    return f"CLAUDE_CONFIG_DIR={tilde(home)} claude auth login"


def tilde(path: Path) -> str:
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)
