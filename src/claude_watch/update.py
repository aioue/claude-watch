"""`U` in --watch: look for a newer claude-watch, install it the way this copy was installed, restart into it.

Stdlib only. Nothing here runs unless `U` is pressed. How this copy was installed decides both steps:

- Homebrew (the package sits under .../Cellar/claude-watch/): the latest GitHub release is compared with this
  version; when newer, `brew update` then `brew upgrade aioue/tap/claude-watch`.
- A git checkout (homelab's `python -m claude_watch` from src/, or an editable install): `git fetch`, then
  `git pull --ff-only` when the branch is behind and the tree is clean. A tree with local changes is left alone.
  Either way, code on disk that changed since this process started counts as an update.
- uv or pipx: the latest release is compared; when newer, reinstalled at its tag, as the README installs it.

The restart replaces this process (exec) with the same arguments once the terminal is restored.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

REPO = "aioue/claude-watch"
RELEASES_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
TAP_FORMULA = "aioue/tap/claude-watch"
PACKAGE = Path(__file__).resolve().parent

Runner = Callable[..., subprocess.CompletedProcess]


def code_fingerprint(package: Path = PACKAGE) -> tuple[int, int]:
    """(file count, newest mtime in ns) of the package's .py files: changes when the code on disk changes."""
    times = []
    for path in package.glob("*.py"):
        try:
            times.append(path.stat().st_mtime_ns)
        except OSError:
            continue
    return len(times), max(times, default=0)


STARTED_WITH = code_fingerprint()  # the code this process loaded


@dataclass(frozen=True)
class Install:
    kind: str  # brew, git, uv, pipx or other
    root: Path | None = None  # the Homebrew prefix, or the git checkout


def detect(package: Path = PACKAGE, prefix: str = sys.prefix) -> Install:
    """How this copy of claude-watch was installed, from where its code and its Python live."""
    parts = package.parts
    if "Cellar" in parts:
        index = parts.index("Cellar")
        if index + 1 < len(parts) and parts[index + 1] == "claude-watch":
            return Install("brew", Path(*parts[:index]))
    for parent in package.parents:
        if (parent / ".git").exists() and (parent / "pyproject.toml").is_file():
            return Install("git", parent)
    if "uv-tools" in prefix or f"{os.sep}uv{os.sep}tools{os.sep}" in prefix:
        return Install("uv")
    if "pipx" in prefix:
        return Install("pipx")
    return Install("other")


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def latest_release(opener: Callable[..., object] = urllib.request.urlopen) -> str | None:
    """The latest release's version on GitHub, without its leading v, or None when it cannot be read."""
    request = urllib.request.Request(
        RELEASES_URL, headers={"Accept": "application/vnd.github+json", "User-Agent": "claude-watch"}
    )
    try:
        with opener(request, timeout=15) as response:  # type: ignore[operator]
            tag = json.loads(response.read()).get("tag_name")
    except urllib.error.URLError, OSError, ValueError, AttributeError:
        return None
    return tag.lstrip("v") if isinstance(tag, str) and version_key(tag) else None


@dataclass(frozen=True)
class Outcome:
    message: str
    restart: bool = False
    ok: bool = True


def _run(runner: Runner, argv: list[str], cwd: Path | None = None, timeout: int = 300) -> tuple[bool, str]:
    """(succeeded, the last line of its output): enough for a one-line message."""
    try:
        result = runner(argv, capture_output=True, text=True, timeout=timeout, check=False, cwd=cwd)
    except OSError, subprocess.TimeoutExpired:
        return False, f"`{argv[0]}` did not run"
    output = ((result.stdout or "") + (result.stderr or "")).strip().splitlines()
    return result.returncode == 0, (output[-1] if output else "")


def _update_git(root: Path, runner: Runner, fingerprint: Callable[[], tuple[int, int]]) -> Outcome:
    git = shutil.which("git") or "git"
    ok, said = _run(runner, [git, "-C", str(root), "fetch", "--quiet"], timeout=60)
    if not ok:
        return Outcome(f"update: git fetch failed: {said}", ok=False)
    _, behind = _run(runner, [git, "-C", str(root), "rev-list", "--count", "HEAD..@{upstream}"])
    _, dirty = _run(runner, [git, "-C", str(root), "status", "--porcelain", "--untracked-files=no"])
    pulled = ""
    if behind.isdigit() and int(behind) > 0:
        if dirty:
            pulled = f"{behind} new commit(s) not pulled: {root.name} has local changes; "
        else:
            ok, said = _run(runner, [git, "-C", str(root), "pull", "--ff-only", "--quiet"], timeout=120)
            if not ok:
                return Outcome(f"update: git pull failed: {said}", ok=False)
            pulled = f"pulled {behind} commit(s); "
    if fingerprint() != STARTED_WITH:
        return Outcome(f"{pulled}restarting into the code in {root}", restart=True)
    return Outcome(f"{pulled}already running the code in {root}" if pulled else f"up to date ({root} is current)")


def check_and_update(
    current: str,
    install: Install | None = None,
    runner: Runner = subprocess.run,
    latest: Callable[[], str | None] = latest_release,
    fingerprint: Callable[[], tuple[int, int]] = code_fingerprint,
) -> Outcome:
    """Look for a newer version and install it. `restart` says whether to exec into it."""
    install = install or detect()
    if install.kind == "git" and install.root is not None:
        return _update_git(install.root, runner, fingerprint)
    newest = latest()
    if newest is None:
        return Outcome("update: could not read the latest release from GitHub", ok=False)
    if version_key(newest) <= version_key(current):
        return Outcome(f"up to date ({current} is the latest release)")
    source = f"git+https://github.com/{REPO}@v{newest}"
    if install.kind == "brew":
        brew = str(install.root / "bin" / "brew") if install.root else "brew"
        _run(runner, [brew, "update", "--quiet"], timeout=300)  # the tap must know the release; a failure shows below
        steps = [[brew, "upgrade", TAP_FORMULA]]
    elif install.kind == "uv":
        steps = [[shutil.which("uv") or "uv", "tool", "install", "--force", source]]
    elif install.kind == "pipx":
        steps = [[shutil.which("pipx") or "pipx", "install", "--force", source]]
    else:
        return Outcome(f"{newest} is out ({current} here): update it the way you installed it", ok=False)
    for step in steps:
        ok, said = _run(runner, step)
        if not ok:
            return Outcome(f"update to {newest} failed: {said}", ok=False)
    return Outcome(f"updated {current} → {newest}; restarting", restart=True)


class Restart(Exception):
    """Raised inside the live view so the terminal is restored before the exec."""

    def __init__(self, path: str, argv: list[str], env: dict[str, str]):
        super().__init__(path)
        self.path, self.argv, self.env = path, argv, env

    def exec(self) -> None:
        sys.stdout.flush()
        sys.stderr.flush()
        os.execve(self.path, self.argv, self.env)


def restart_command(
    install: Install,
    orig_argv: list[str] | None = None,
    executable: str = sys.executable,
    env: Mapping[str, str] | None = None,
) -> Restart:
    """How to start the updated copy with the same arguments.

    Homebrew goes through its launcher (bin/claude-watch), without the PYTHONPATH the old launcher set, which still
    names the old version's folder. A console script (uv, pipx) is run again by its path. Anything else (python -m,
    a git checkout) runs the same command line again.
    """
    orig_argv = list(sys.orig_argv if orig_argv is None else orig_argv)
    env = dict(os.environ if env is None else env)
    args = orig_argv[orig_argv.index("claude_watch") + 1 :] if "claude_watch" in orig_argv else orig_argv[2:]
    if install.kind == "brew" and install.root is not None:
        launcher = str(install.root / "bin" / "claude-watch")
        env.pop("PYTHONPATH", None)
        return Restart(launcher, [launcher, *args], env)
    script = orig_argv[1] if len(orig_argv) > 1 else ""
    if "claude_watch" not in orig_argv and script and Path(script).is_file() and os.access(script, os.X_OK):
        return Restart(script, [script, *orig_argv[2:]], env)
    return Restart(executable, orig_argv, env)
