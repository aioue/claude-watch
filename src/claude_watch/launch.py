"""Run a command in a new pane or window of the terminal claude-watch itself runs in. Stdlib only.

Used to sign a Claude home in from a click on its `run: ... claude auth login` hint. The terminal is
recognised from the environment it gave claude-watch, most specific first:

- tmux ($TMUX): a split below, in the same tmux window (whatever terminal tmux runs in);
- Rex ($REX_BLOCK): a block split below claude-watch's own, with `rex run`;
- iTerm2 ($TERM_PROGRAM iTerm.app): a split below claude-watch's own session ($ITERM_SESSION_ID), by AppleScript;
- Terminal.app ($TERM_PROGRAM Apple_Terminal): a new window, by AppleScript.

Anything else gets None from `open_in_terminal`, and the caller copies the command instead. The command runs
from a small script in a private temporary folder: it changes directory, runs the command, and waits for Enter
so its output stays readable. The script holds no secret, only the command shown on screen.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from . import auth as claude_auth

Runner = Callable[..., subprocess.CompletedProcess]


def config_dir(home: Path) -> str | None:
    """CLAUDE_CONFIG_DIR for a home as auth.read_login runs it: unset for ~/.claude, else the home's path."""
    return None if home.expanduser().resolve() == claude_auth.DEFAULT_CONFIG.resolve() else str(home)


def login_argv(home: Path, email: str = "") -> list[str]:
    """`claude auth login` for one home (see config_dir), with `--email` filling in the account when known."""
    claude = shutil.which("claude") or "claude"
    fill = ["--email", email] if email else []
    folder = config_dir(home)
    if folder is None:
        return ["/usr/bin/env", "-u", "CLAUDE_CONFIG_DIR", claude, "auth", "login", *fill]
    return ["/usr/bin/env", f"CLAUDE_CONFIG_DIR={folder}", claude, "auth", "login", *fill]


# Run after a login succeeds, by the Python running claude-watch (-I: nothing from the folder it runs in). It
# asks which account the home is now signed in to and, when another home already uses that account (same email
# and organisation), signs this home out again and says why. The browser decides the account: when it is already
# signed in to claude.ai, the login takes that account whatever --email says.
GUARD = """
import json, os, subprocess, sys
spec = json.loads(sys.argv[1])
env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
if spec["config_dir"]:
    env["CLAUDE_CONFIG_DIR"] = spec["config_dir"]
status = subprocess.run([spec["claude"], "auth", "status", "--json"], capture_output=True, text=True, env=env)
try:
    data = json.loads(status.stdout)
except ValueError:
    sys.exit(0)
email, org = (data.get("email") or "").lower(), data.get("orgId") or ""
for taken_email, taken_org, home in spec["taken"]:
    if email and email == taken_email and org == taken_org:
        subprocess.run([spec["claude"], "auth", "logout"], env=env, capture_output=True)
        print(f"\\nSigned in as {data.get('email')}, the account {home} already uses, so this was signed out again.")
        print("The browser used the claude.ai account it was signed in to. Sign out of claude.ai there, or open")
        print("the login link in a private window, then click the hint again.")
        sys.exit(1)
"""


def guard_argv(home: Path, taken: list[tuple[str, str, str]]) -> list[str] | None:
    """The check run after a login (see GUARD), or None when no other home is signed in."""
    if not taken:
        return None
    spec = {"config_dir": config_dir(home), "claude": shutil.which("claude") or "claude", "taken": taken}
    return [sys.executable, "-I", "-c", GUARD, json.dumps(spec)]


def write_script(argv: list[str], cwd: Path, title: str, after: list[str] | None = None) -> Path:
    """An executable sh script that runs `argv` in `cwd`, then `after` when that succeeded, and waits for Enter.

    Owner-only, in its own folder.
    """
    folder = Path(tempfile.mkdtemp(prefix="claude-watch-"))
    script = folder / "run.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"printf '\\033]0;%s\\033\\\\' {shlex.quote(title)}\n"
        f"cd {shlex.quote(str(cwd))} || exit 1\n"
        f"{shlex.join(argv)}\n"
        "status=$?\n"
        + (f'if [ "$status" -eq 0 ]; then {shlex.join(after)}; status=$?; fi\n' if after else "")
        + 'printf "\\n[exited %s] Press Enter to close. " "$status"\n'
        "read -r _\n"
        f"rm -rf {shlex.quote(str(folder))}\n",
        encoding="utf-8",
    )
    script.chmod(0o700)
    return script


def _applescript_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def terminal_kind(env: Mapping[str, str]) -> str | None:
    """Which terminal claude-watch runs in, as far as launching goes: tmux, rex, iterm, apple or None."""
    if env.get("TMUX"):
        return "tmux"
    if env.get("REX_BLOCK"):
        return "rex"
    program = env.get("TERM_PROGRAM", "")
    if program == "iTerm.app" or env.get("ITERM_SESSION_ID"):
        return "iterm"
    if program == "Apple_Terminal":
        return "apple"
    return None


def launch_command(script: Path, env: Mapping[str, str]) -> list[str] | None:
    """The argv that opens `script` in a new pane of this terminal, or None when the terminal is not known."""
    kind = terminal_kind(env)
    if kind == "tmux":
        return [shutil.which("tmux") or "tmux", "split-window", "-v", "-l", "40%", str(script)]
    if kind == "rex":
        # The rex beside the server that owns this block ($REX_BIN_DIR), else the one on PATH.
        bundled = Path(env.get("REX_BIN_DIR", "")) / "rex"
        rex = str(bundled) if env.get("REX_BIN_DIR") and bundled.is_file() else shutil.which("rex") or "rex"
        return [rex, "run", "-b", env["REX_BLOCK"], "--split=below", "--ratio", "40", "--shell=none", "--", str(script)]
    if kind == "iterm":
        # ITERM_SESSION_ID is "w0t0p0:<unique id>": split that session, not whichever one has focus.
        unique = env.get("ITERM_SESSION_ID", "").partition(":")[2]
        command = _applescript_string(str(script))
        split = f"split horizontally with default profile command {command}"
        lines = [
            'tell application "iTerm2"',
            "  set target to missing value",
            "  repeat with w in windows",
            "    repeat with t in tabs of w",
            "      repeat with s in sessions of t",
            f"        if unique id of s is {_applescript_string(unique)} then set target to s",
            "      end repeat",
            "    end repeat",
            "  end repeat",
            "  if target is missing value then set target to current session of current window",
            f"  tell target to {split}",
            "end tell",
        ]
        return ["/usr/bin/osascript", "-e", "\n".join(lines)]
    if kind == "apple":
        script_text = f'tell application "Terminal" to do script {_applescript_string(shlex.quote(str(script)))}'
        return ["/usr/bin/osascript", "-e", script_text, "-e", 'tell application "Terminal" to activate']
    return None


def open_in_terminal(
    argv: list[str],
    cwd: Path,
    title: str,
    env: Mapping[str, str] | None = None,
    runner: Runner = subprocess.run,
    after: list[str] | None = None,
) -> str | None:
    """Run `argv` from `cwd` in a new pane of this terminal. Returns where it opened, or None when it could not."""
    env = os.environ if env is None else env
    kind = terminal_kind(env)
    if kind is None:
        return None
    script = write_script(argv, cwd, title, after)
    command = launch_command(script, env)
    try:
        result = runner(command, capture_output=True, text=True, timeout=15, check=False)
    except OSError, subprocess.TimeoutExpired:
        result = None
    if result is None or result.returncode != 0:
        shutil.rmtree(script.parent, ignore_errors=True)
        return None
    return {"tmux": "tmux", "rex": "Rex", "iterm": "iTerm2", "apple": "Terminal"}[kind]
