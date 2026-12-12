"""Estimate what re-warming a cold prompt cache costs, as a percent of the 5-hour session limit.

On a subscription plan the limit is not published in tokens, so it is calibrated from the
user's own transcripts: the usage endpoint says "X% of the Session window is used", and the
transcripts say how much weighted work happened inside that window. Dividing gives the cost
of one percent. Stdlib only, no network. Reading transcripts is the only I/O.

ASSUMPTION: plan limits are cost-weighted, i.e. a turn consumes the limit in proportion to its
API price (cache reads cheap, cache writes dear, output dearer still, bigger models dearer).
Anthropic does not document this. If it is wrong the percentages are wrong by a constant
factor per model, but the shape (re-cache a big cold session costs more) still holds.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import tail

SESSION_WINDOW = timedelta(hours=5)
# Below this the used percent is too coarse (rounding to whole percents) to divide by.
MIN_USED_PERCENT = 2.0
# Below this weighted cost there is too little data for a stable ratio.
MIN_WINDOW_COST = 0.05

# Price per million tokens (input, output) in USD. Source: claude-api skill "Current Models"
# table, cached 2026-11-03, read 2026-12-07. Haiku 5.5 is the up-to-100K-prompt rate.
PRICES: dict[str, tuple[float, float]] = {
    "claude-fable-5-2": (8.00, 40.00),
    "claude-fable-5-1": (10.00, 50.00),
    "claude-fable-5": (10.00, 50.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-opus-4-7": (5.00, 25.00),
    "claude-opus-4-6": (5.00, 25.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
}
FALLBACK_MODEL = "claude-sonnet-5-5"  # unknown models are priced as this, and flagged
# Multipliers on the model's base input price. PRICES holds only input and output prices, so there
# is nothing to derive the read weight from. Published 5.x list prices put a cache read at 0.05x
# input (Opus 5.5: read $0.20 against input $4.00), which is what is used here. An earlier version
# used 0.1x, which overweighted reads (the largest part of a long session's tokens) by 2x.
# If PRICES ever gains read prices, derive this per model from them instead.
W_INPUT = 1.0
W_WRITE_5M = 1.25
W_WRITE_1H = 2.0
W_READ = 0.05


@dataclass
class _FileState:
    """One transcript's turns so far, and where the last read stopped, so a grown file parses only its new lines."""

    marker: tail.Marker | None = None
    by_key: dict[str, _Turn] = field(default_factory=dict)
    turns: list[_Turn] = field(default_factory=list)  # by_key's values, plus an unfinished last line if it parses


# Per-file parse cache: real path -> state. Unchanged files are not re-read; grown files read the new lines only.
_FILE_CACHE: dict[Path, _FileState] = {}


@dataclass(frozen=True)
class Calibration:
    cost_per_percent: float  # weighted cost (USD-equivalent) of one percent of the session limit
    window_cost: float
    used_percent: float
    turns: int
    unknown_models: tuple[str, ...]


@dataclass(frozen=True)
class _Turn:
    key: str
    at: datetime
    cost: float
    unknown_model: str | None


def _price(model: str | None) -> tuple[float, float, bool]:
    """(input $/MTok, output $/MTok, known)."""
    if model in PRICES:
        return (*PRICES[model], True)
    return (*PRICES[FALLBACK_MODEL], False)


def turn_cost(usage: dict, model: str | None) -> float:
    """Weighted cost of one assistant turn: its price, in dollars, assuming cost-weighted limits."""
    price_in, price_out, _ = _price(model)
    created = usage.get("cache_creation")
    if isinstance(created, dict):
        w5 = created.get("ephemeral_5m_input_tokens") or 0
        w1 = created.get("ephemeral_1h_input_tokens") or 0
    else:
        w5, w1 = usage.get("cache_creation_input_tokens") or 0, 0  # no split: assume 5m
    weighted_in = (
        (usage.get("input_tokens") or 0) * W_INPUT
        + w5 * W_WRITE_5M
        + w1 * W_WRITE_1H
        + (usage.get("cache_read_input_tokens") or 0) * W_READ
    )
    return (weighted_in * price_in + (usage.get("output_tokens") or 0) * price_out) / 1_000_000


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _add_line(path: Path, by_key: dict[str, _Turn], line: str) -> None:
    """Parse one transcript line into `by_key`: an assistant turn with usage replaces an earlier copy of itself."""
    if '"assistant"' not in line:  # cheap pre-filter before json.loads
        return
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return
    message = record.get("message") if isinstance(record, dict) else None
    if record.get("type") != "assistant" or not isinstance(message, dict):
        return
    usage = message.get("usage")
    at = _parse_time(record.get("timestamp"))
    if not isinstance(usage, dict) or at is None:
        return
    model = message.get("model")
    if model == "<synthetic>":
        return
    msg_id = message.get("id")
    key = f"{msg_id}|{record.get('requestId') or ''}" if msg_id else f"{path}|{record.get('uuid') or len(by_key)}"
    unknown = model if (isinstance(model, str) and model not in PRICES) else None
    by_key[key] = _Turn(key, at, turn_cost(usage, model if isinstance(model, str) else None), unknown)


def _parse_file(path: Path, state: _FileState) -> None:
    """Bring `state` up to date: assistant turns in one transcript, streamed duplicates collapsed to the last record.

    Only lines added since the last call are parsed. A replaced, cut-short or rewritten file starts over.
    A last line with no newline yet is counted in `turns` but not remembered, so it is read again once finished.
    """
    marker, lines, restarted = tail.advance(path, state.marker)
    if restarted:
        state.by_key = {}
    for raw in lines:
        _add_line(path, state.by_key, raw.decode("utf-8", errors="replace"))
    state.marker = marker
    unfinished = marker.tail.strip()
    if unfinished:
        pending = dict(state.by_key)
        _add_line(path, pending, unfinished.decode("utf-8", errors="replace"))
        state.turns = list(pending.values())
    else:
        state.turns = list(state.by_key.values())


def _entries(directory: str) -> list[os.DirEntry[str]]:
    """The entries of `directory`, or none when it is missing or unreadable."""
    try:
        with os.scandir(directory) as entries:
            return list(entries)
    except OSError:
        return []


def walk_transcripts(root: str, *, sessions: bool = True, subagents: bool = True) -> Iterator[os.DirEntry[str]]:
    """Transcript entries under a Claude projects folder: `*/*.jsonl` and `*/*/subagents/agent-*.jsonl`.

    One directory listing per folder, no stat: a caller that wants the mtime asks the entry, which stats the
    file once and remembers the answer. Symlinked folders are followed, as a glob would. Entries that are not
    regular files (a folder named x.jsonl) are the caller's to skip: check `entry.is_file()`.
    """
    for project in _entries(root):
        if not project.is_dir():
            continue
        for entry in _entries(project.path):
            if sessions and entry.name.endswith(".jsonl"):
                yield entry
            if subagents and entry.is_dir():
                for agent in _entries(os.path.join(entry.path, "subagents")):
                    if agent.name.startswith("agent-") and agent.name.endswith(".jsonl"):
                        yield agent


def _transcripts(homes: list[Path], since: datetime) -> list[Path]:
    """Transcripts modified since `since`, each real file once.

    Homes are often symlinks to one another (a spare account folder pointing at the live one), and a transcript
    can be linked into several places. Counting a file twice would double its cost, so files are identified by
    (device, inode), which is what resolve() used to establish, but from the one stat that the mtime check needs
    anyway, not ten lstat calls per file. The mtime check comes first so old files cost nothing more.
    """
    found: dict[tuple[int, int], Path] = {}
    cutoff = since.timestamp()
    for home in homes:
        try:
            root = str(home.resolve())  # once per home, not per file
        except OSError:
            continue
        for entry in walk_transcripts(root):
            try:
                if not entry.is_file():
                    continue
                stat = entry.stat()
            except OSError:
                continue
            if stat.st_mtime >= cutoff:
                found.setdefault((stat.st_dev, stat.st_ino), Path(entry.path))
    return list(found.values())


def _turns_for(path: Path) -> list[_Turn]:
    state = _FILE_CACHE.setdefault(path, _FileState())
    try:
        _parse_file(path, state)
    except OSError:
        _FILE_CACHE.pop(path, None)
        return []
    return state.turns


def calibrate(
    homes: list[Path],
    session_used: float | None,
    session_resets_at: datetime | None,
    now: datetime,
) -> Calibration | None:
    """Weighted cost per percent of the session limit, or None when the data is too thin."""
    if session_used is None or session_resets_at is None or session_used < MIN_USED_PERCENT:
        return None
    start = session_resets_at - SESSION_WINDOW
    unique: dict[str, _Turn] = {}  # across files too: a resumed session can repeat a message
    for path in _transcripts(homes, start):
        for turn in _turns_for(path):
            if start <= turn.at <= now:
                unique[turn.key] = turn
    cost = sum(turn.cost for turn in unique.values())
    if cost < MIN_WINDOW_COST:
        return None
    unknown = tuple(sorted({t.unknown_model for t in unique.values() if t.unknown_model}))
    return Calibration(cost / session_used, cost, session_used, len(unique), unknown)


def recache_percent(tokens: int, ttl_seconds: int, model: str | None, cal: Calibration | None) -> float | None:
    """Percent of the session limit that rewriting `tokens` of cold cache would use."""
    if cal is None or cal.cost_per_percent <= 0:
        return None
    price_in, _, _ = _price(model)
    write = W_WRITE_1H if ttl_seconds >= 3600 else W_WRITE_5M
    return tokens * write * price_in / 1_000_000 / cal.cost_per_percent
