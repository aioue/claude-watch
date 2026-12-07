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
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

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

# Per-file parse cache: real path -> (mtime_ns, size, turns). Unchanged files are not re-read.
_FILE_CACHE: dict[Path, tuple[int, int, list[_Turn]]] = {}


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


def _parse_file(path: Path) -> list[_Turn]:
    """Assistant turns in one transcript, streamed duplicates collapsed to the last record."""
    by_key: dict[str, _Turn] = {}
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if '"assistant"' not in line:  # cheap pre-filter before json.loads
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                message = record.get("message") if isinstance(record, dict) else None
                if record.get("type") != "assistant" or not isinstance(message, dict):
                    continue
                usage = message.get("usage")
                at = _parse_time(record.get("timestamp"))
                if not isinstance(usage, dict) or at is None:
                    continue
                model = message.get("model")
                if model == "<synthetic>":
                    continue
                msg_id = message.get("id")
                key = (
                    f"{msg_id}|{record.get('requestId') or ''}"
                    if msg_id
                    else f"{path}|{record.get('uuid') or len(by_key)}"
                )
                unknown = model if (isinstance(model, str) and model not in PRICES) else None
                by_key[key] = _Turn(key, at, turn_cost(usage, model if isinstance(model, str) else None), unknown)
    except OSError:
        return []
    return list(by_key.values())


def _transcripts(homes: list[Path], since: datetime) -> list[Path]:
    """Real paths of transcripts modified since `since`; one symlinked home counts once."""
    found: dict[Path, None] = {}
    cutoff = since.timestamp()
    for home in homes:
        try:
            root = home.resolve()
            candidates = list(root.glob("*/*.jsonl")) + list(root.glob("*/*/subagents/agent-*.jsonl"))
        except OSError:
            continue
        for path in candidates:
            try:
                real = path.resolve()
                if real.stat().st_mtime >= cutoff:
                    found[real] = None
            except OSError:
                continue
    return list(found)


def _turns_for(path: Path) -> list[_Turn]:
    try:
        stat = path.stat()
    except OSError:
        return []
    cached = _FILE_CACHE.get(path)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2]
    turns = _parse_file(path)
    _FILE_CACHE[path] = (stat.st_mtime_ns, stat.st_size, turns)
    return turns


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
