"""Settings claude-watch saves for itself: ~/.config/claude-watch/config.json ($XDG_CONFIG_HOME if set). Stdlib only.

Only what a prompt in --watch changed lives here (so far the usage interval). A command-line flag wins over it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base).expanduser() if base else Path.home() / ".config") / "claude-watch" / "config.json"


def load(path: Path | None = None) -> dict:
    """The saved settings, or {} when there are none or the file is unreadable."""
    try:
        data = json.loads((path or config_path()).read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def save(changes: dict, path: Path | None = None) -> Path:
    """Merge `changes` into the saved settings, atomically. Returns the file written."""
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({**load(path), **changes}, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return path


def usage_interval(path: Path | None = None) -> int | None:
    """The saved usage interval in seconds, or None."""
    value = load(path).get("usage_interval")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
