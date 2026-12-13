"""Show how long each recent Claude session's prompt cache stays warm, as a tree.

Reads session transcripts from every Claude home (~/.claude and each ~/.claude-* directory
by default; desktop and CLI sessions both write there). Works out the cache TTL and
expiry from each session's last assistant turn. Subagent transcripts live under
<project>/<parent-session-id>/subagents/agent-<id>.jsonl, so they are nested under
their parent session, with their description and status from agent-<id>.meta.json.
Sessions started from a T3 Code thread are grouped under that thread, titled from
T3's read-only state database. A sign-in block shows when each home's Claude login
ends, from `claude auth status`.

Stdlib only. Read-only: never writes to transcripts, settings or the T3 database.

Usage:
    claude-watch              # sessions active in the last 2h, subagents nested
    claude-watch --hours 6    # widen the window
    claude-watch --watch 30   # live view: q quit, r re-read, c cold rows,
                              # j/k select, y copy resume
    claude-watch --tmux       # one line for a tmux status bar, from files only
    claude-watch --statusline # Claude Code statusLine command: saves plan limits, prints one line
    claude-watch --json       # machine-readable tree
    claude-watch --file PATH  # one specific transcript
    claude-watch --projects DIR --projects DIR2  # other Claude homes
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import sys
import textwrap
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import __version__, estimate, launch, settings, tail, term, update
from . import alerts as claude_alerts
from . import auth as claude_auth
from . import usage as plan_usage

HOME = Path.home()

DEFAULT_T3_DB = HOME / ".t3" / "userdata" / "statev2.sqlite"
TTL_1H = 3600
TTL_5M = 300

# Width breakpoints (terminal columns), checked on every frame. Each is the narrowest width of its band:
#   >= WIDE_MIN    Plan usage and Sign-in side by side; cache box full width
#   >= FULL_MIN    stacked boxes, every column
#   >= MEDIUM_MIN  PROJECT column dropped (the parent's title gets "project · "), usage bar 12 cells
#   >= NARROW_MIN  SESSION column dropped too, usage bar 8 cells, no banner subtitle, sign-in is tick + countdown
#   below that     STATE becomes one letter (W/C), WARM-UP dropped, usage rows lose the bar
# MIN_WIDTH is the narrowest layout drawn; a terminal narrower than that just clips it.
WIDE_MIN = 150
FULL_MIN = 100
MEDIUM_MIN = 80
NARROW_MIN = 60
MIN_AUTH_BOX = 60  # side by side, the narrowest Sign-in box (cells) the Plan usage box may leave
MIN_AUTH_ROWS = 3  # side by side, the Sign-in box is at least this many rows tall inside
MIN_WIDTH = 40
UNTITLED_THREAD = "T3 thread (title not found)"
# Sessions started by a T3 Code thread open with this sender line in their first user message.
# They are agent-to-agent sessions with no Claude parent transcript, so the thread is the parent.
T3_SENDER = re.compile(r'T3 Code: the agent in T3 thread "([0-9a-f-]{36})"')


@dataclass(frozen=True)
class CacheState:
    anchor: str  # ISO timestamp of the request that last touched the cache
    ttl_seconds: int  # from the most recent turn that wrote cache
    ttl_source: str  # "1h", "5m", or "unknown (defaulted to 5m)"
    expires_at: str
    remaining_seconds: int  # negative when cold
    warm: bool
    recache_tokens: int  # tokens the next request would re-write if the cache is cold
    previous_ttl_seconds: int | None = None  # TTL of the cache write before the latest one, if any


@dataclass(frozen=True)
class SessionRow:
    session_id: str
    project: str
    title: str
    path: str
    state: CacheState | None
    parent_id: str | None = None  # subagents: parent session id; T3 sessions: "t3:<thread id>"
    agent_type: str = ""  # subagents only
    running: bool | None = None  # subagents only; None when the meta file does not say
    first_prompt: str = ""  # first line of the first user message, to rebuild a title cut short at its source
    t3_threads: tuple[str, ...] = ()  # T3 thread ids named in this session's T3-originated records
    model: str = ""  # model of the last assistant message; prices the re-cache estimate
    cwd: str = ""  # working directory of the latest record; where `claude --resume` must run


@dataclass
class TreeNode:
    row: SessionRow
    children: list[TreeNode] = field(default_factory=list)


def parse_ts(value: str) -> datetime:
    """Parse Claude's ISO timestamps (for example 2026-11-22T01:41:40.112Z)."""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _usage_step(record: dict, request_start: datetime | None) -> tuple[datetime | None, tuple | None]:
    """One record's part of the usage walk: (request_start afterwards, (request_start, usage) if it is a turn).

    The cache lifetime counts from the start of the request that wrote it, not from the
    reply's timestamp, which lands after streaming finishes. The request starts when the
    latest user or tool-result record was written, so that record's time is the anchor.
    """
    kind = record.get("type")
    if kind == "user":
        stamp = record.get("timestamp")
        if isinstance(stamp, str):
            with contextlib.suppress(ValueError):
                request_start = parse_ts(stamp)
        return request_start, None
    if kind != "assistant":
        return request_start, None
    message = record.get("message")
    if not isinstance(message, dict):
        return request_start, None
    usage = message.get("usage")
    timestamp = record.get("timestamp")
    if not isinstance(usage, dict) or not isinstance(timestamp, str):
        return request_start, None
    try:
        reply_time = parse_ts(timestamp)
    except ValueError:
        return request_start, None
    return request_start, (request_start or reply_time, usage)


def t3_thread_of(records: Iterable[dict]) -> str | None:
    """The T3 thread that started this session, from its first user message, if any."""
    for record in records:
        if record.get("type") != "user":
            continue
        content = record.get("message", {}).get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = " ".join(part.get("text", "") for part in content if isinstance(part, dict))
        else:
            text = ""
        match = T3_SENDER.search(text)
        return match.group(1) if match else None
    return None


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def t3_thread_titles(db: Path, thread_ids: Iterable[str]) -> dict[str, str]:
    """Titles for T3 thread ids from T3's state database, opened read-only.

    `immutable=1` skips locking and the write-ahead log, so a title saved in the last
    instant may be missing. Any database error returns no titles rather than failing the run.
    """
    ids = sorted(set(thread_ids))
    if not ids or not db.is_file():
        return {}
    try:
        connection = sqlite3.connect(f"{db.as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        return {}
    try:
        marks = ",".join("?" * len(ids))
        rows = connection.execute(
            f"SELECT thread_id, title FROM orchestration_v2_projection_threads WHERE thread_id IN ({marks})",
            ids,
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        connection.close()
    return {thread: title for thread, title in rows if isinstance(title, str) and title}


def t3_first_prompts(db: Path, thread_ids: Iterable[str]) -> dict[str, str]:
    """The first line of each T3 thread's first user message, from T3's state database, opened read-only.

    T3 titles a thread from that line and cuts it short. A session's own first prompt can be a later
    message (a Claude session T3 started mid-thread), so the thread's first message is the only full copy.
    Same read-only `immutable=1` open and error handling as t3_thread_titles.
    """
    ids = sorted(set(thread_ids))
    if not ids or not db.is_file():
        return {}
    try:
        connection = sqlite3.connect(f"{db.as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        return {}
    try:
        marks = ",".join("?" * len(ids))
        rows = connection.execute(
            "SELECT thread_id, json_extract(payload_json, '$.text') FROM orchestration_v2_projection_messages"
            f" WHERE role = 'user' AND thread_id IN ({marks}) ORDER BY created_at",
            ids,
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        connection.close()
    first: dict[str, str] = {}
    for thread, text in rows:
        if thread not in first and isinstance(text, str) and text.strip():
            first[thread] = text.strip().splitlines()[0]
    return first


def _cut_short(title: str) -> bool:
    return title.rstrip().endswith(("...", "…"))


def _expand_from_t3(roots: list[TreeNode], db: Path) -> list[TreeNode]:
    """Rebuild top-level titles still cut short, from the first message of the T3 thread they belong to."""
    wanted = {thread for node in roots if _cut_short(node.row.title) for thread in node.row.t3_threads}
    prompts = t3_first_prompts(db, wanted)
    if not prompts:
        return roots
    out = []
    for node in roots:
        title = node.row.title
        if _cut_short(title):
            for thread in node.row.t3_threads:
                title = expand_title(title, prompts.get(thread, ""))
                if not _cut_short(title):
                    break
        out.append(TreeNode(replace(node.row, title=title), node.children) if title != node.row.title else node)
    return out


def _ttl_from_usage(usage: dict) -> tuple[int, str] | None:
    """Return (ttl_seconds, label) if this turn wrote cache, else None."""
    buckets = usage.get("cache_creation")
    if isinstance(buckets, dict):
        if (buckets.get("ephemeral_1h_input_tokens") or 0) > 0:
            return TTL_1H, "1h"
        if (buckets.get("ephemeral_5m_input_tokens") or 0) > 0:
            return TTL_5M, "5m"
    if (usage.get("cache_creation_input_tokens") or 0) > 0:
        return TTL_5M, "unknown (defaulted to 5m)"
    return None


def _state_from_usage(usage_records: list[tuple[datetime, dict]], now: datetime) -> CacheState | None:
    """The cache state from (request_start, usage) turns, oldest first. None when there are none."""
    if not usage_records:
        return None

    anchor_ts, last_usage = usage_records[-1]  # any request refreshes the cache, so use the newest turn

    # The TTL comes from the most recent cache write. The write before it shows a TTL drop: Claude Code
    # reportedly moves subscription sessions from 1h to 5m cache once they draw on usage credits.
    writes = [found for _, usage in usage_records if (found := _ttl_from_usage(usage)) is not None]
    ttl_seconds, ttl_label = writes[-1] if writes else (TTL_5M, "unknown (defaulted to 5m)")
    previous_ttl = writes[-2][0] if len(writes) >= 2 else None

    expires = anchor_ts.timestamp() + ttl_seconds
    remaining = int(expires - now.timestamp())

    # If the cache went cold, the next request re-writes everything the last turn read or wrote.
    recache = int(last_usage.get("cache_read_input_tokens") or 0) + int(
        last_usage.get("cache_creation_input_tokens") or 0
    )

    return CacheState(
        anchor=anchor_ts.isoformat(),
        ttl_seconds=ttl_seconds,
        ttl_source=ttl_label,
        expires_at=datetime.fromtimestamp(expires, tz=UTC).isoformat(),
        remaining_seconds=remaining,
        warm=remaining > 0,
        recache_tokens=recache,
        previous_ttl_seconds=previous_ttl,
    )


def first_prompt_line(records: Iterable[dict]) -> str:
    """First non-blank line of the session's first user message (up to 500 characters), or an empty string."""
    for record in records:
        if record.get("type") != "user" or record.get("isMeta"):
            continue
        content = record.get("message", {}).get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
        else:
            text = ""
        for line in text.splitlines():
            if line.strip():
                return line.strip()[:500]
        return ""
    return ""


def expand_title(title: str, first_line: str) -> str:
    """A title that was cut short at its source ("…" or "..." at the end), rebuilt from the first prompt line.

    T3 Code makes a thread's title from the first prompt and truncates it, and the session's custom title
    inherits that. The table already truncates to the real column width, so a title cut earlier shows less
    than the column could hold. The first line replaces it only when it starts with the title's text
    (compared after stripping whitespace); any other title is returned untouched.
    """
    text = title.strip()
    for mark in ("...", "…"):
        if text.endswith(mark):
            stem = text[: -len(mark)].strip()
            line = first_line.strip()
            return line if stem and line.startswith(stem) and len(line) > len(stem) else title
    return title


def transcript_facts(records: Iterable[dict]) -> tuple[str, str]:
    """(model of the last assistant message, latest cwd) from decoded records; empty strings when absent."""
    model, cwd = "", ""
    for record in records:
        if isinstance(record.get("cwd"), str) and record["cwd"]:
            cwd = record["cwd"]
        message = record.get("message")
        if record.get("type") == "assistant" and isinstance(message, dict):
            name = message.get("model")
            if isinstance(name, str) and name and name != "<synthetic>":
                model = name
    return model, cwd


# Where people keep their checkouts, longest first so "~/src/github/app" is "app", not "github-app".
SOURCE_ROOTS = ("src/github", "src", "code", "projects")


def _folder_name(path: Path) -> str:
    """Claude Code names a project folder after its cwd, with every "/" and "." replaced by "-"."""
    return re.sub(r"[/.]", "-", str(path))


def project_label(folder: str, home: Path | None = None) -> str:
    """Turn a Claude project folder name such as -home-me-src-github-app into 'app'.

    The prefix comes from the home directory (Claude's folder name is the cwd with "/" and "." turned
    into "-"), then the usual source roots under it, then the bare home. The home itself is '~'.
    """
    base = _folder_name(home if home is not None else Path.home())
    if folder == base:
        return "~"
    for root in SOURCE_ROOTS:
        prefix = f"{base}-{_folder_name(Path(root))}-"
        if folder.startswith(prefix) and len(folder) > len(prefix):
            return folder[len(prefix) :]
    if folder.startswith(base + "-") and len(folder) > len(base) + 1:
        return folder[len(base) + 1 :]
    return folder.lstrip("-") or folder


Candidate = tuple[Path, float]  # a transcript and the mtime it was seen with: stat-ed once per scan


def _recent(entries: Iterable[os.DirEntry[str]], within_seconds: float, now_ts: float) -> list[Candidate]:
    """Regular files among `entries` modified within the window, newest first; one stat each, kept."""
    recent: list[Candidate] = []
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if now_ts - mtime <= within_seconds:
            recent.append((Path(entry.path), mtime))
    recent.sort(key=lambda candidate: candidate[1], reverse=True)
    return recent


def recent_transcripts(projects_dir: Path, within_seconds: float, now_ts: float) -> list[Path]:
    """Top-level session transcripts modified within the window, newest first."""
    entries = estimate.walk_transcripts(str(projects_dir), subagents=False)
    return [path for path, _ in _recent(entries, within_seconds, now_ts)]


def recent_subagent_transcripts(projects_dir: Path, within_seconds: float, now_ts: float) -> list[Path]:
    """Subagent transcripts modified within the window, newest first."""
    entries = estimate.walk_transcripts(str(projects_dir), sessions=False)
    return [path for path, _ in _recent(entries, within_seconds, now_ts)]


@dataclass(frozen=True)
class Found:
    """Where one scan of the Claude homes found recent transcripts, newest first, with the mtime of each.

    A full scan is the expensive part of a refresh (it lists every project folder), so a live view keeps this and
    hands it back to build_tree when only a file it already knows about changed: `restat` brings the mtimes up to
    date with one stat per known file. New files appear at the next full scan.
    """

    top: list[Candidate]
    sub: list[Candidate]

    def restat(self) -> Found:
        return Found(_restat(self.top), _restat(self.sub))


def _restat(candidates: list[Candidate]) -> list[Candidate]:
    fresh: list[Candidate] = []
    for path, _ in candidates:
        try:
            fresh.append((path, os.stat(path).st_mtime))
        except OSError:
            continue  # gone since the scan
    fresh.sort(key=lambda candidate: candidate[1], reverse=True)
    return fresh


def discover(homes: Path | Iterable[Path], within_seconds: float, now_ts: float) -> Found:
    """Scan every home once for recent transcripts: sessions and subagents, newest copy first across homes."""
    if isinstance(homes, Path):
        homes = [homes]
    top: list[Candidate] = []
    sub: list[Candidate] = []
    for home in homes:
        entries = list(estimate.walk_transcripts(str(home)))
        # Only a subagent transcript sits in a "subagents" folder (load_row tells them apart the same way).
        in_subagents = {e.path: os.path.basename(os.path.dirname(e.path)) == "subagents" for e in entries}
        top += _recent((e for e in entries if not in_subagents[e.path]), within_seconds, now_ts)
        sub += _recent((e for e in entries if in_subagents[e.path]), within_seconds, now_ts)
    # Newest copy wins across homes: sort all candidates by mtime (stable, so ties keep the home order).
    top.sort(key=lambda candidate: candidate[1], reverse=True)
    sub.sort(key=lambda candidate: candidate[1], reverse=True)
    return Found(top, sub)


def read_meta(subagent: Path) -> dict:
    meta_path = subagent.with_name(subagent.stem + ".meta.json")
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


@dataclass
class _Scan:
    """What one transcript has been reduced to so far, kept between refreshes so only new lines are parsed.

    Holds the facts load_row needs, not the records: one (request_start, usage) pair per assistant turn,
    plus the latest model, cwd and title and the first prompt. `marker` says where the last read stopped.
    A line still being written is parsed on a throwaway copy, never stored (see _read_scan).
    """

    marker: tail.Marker | None = None
    usage_records: list[tuple[datetime, dict]] = field(default_factory=list)
    request_start: datetime | None = None
    model: str = ""
    cwd: str = ""
    title: str = ""
    thread: str | None = None  # the T3 thread that started the session, from its first user message
    first_line: str = ""  # first line of the first non-meta user message
    mentions: set[str] = field(default_factory=set)  # T3 thread ids named in T3-written records
    seen_user: bool = False
    seen_prompt: bool = False
    seen: int = 0  # the build_tree pass that last used this scan


_SCANS: dict[str, _Scan] = {}
_scan_pass = 0


def _ingest(scan: _Scan, line: bytes) -> None:
    """Fold one transcript line into `scan`. Blank and partly written lines are skipped."""
    text = line.decode("utf-8", errors="replace").strip()
    if not text:
        return
    try:
        record = json.loads(text)
    except json.JSONDecodeError:
        return  # a partly written line is normal while a session is live
    if not isinstance(record, dict):
        return
    scan.request_start, turn = _usage_step(record, scan.request_start)
    if turn is not None:
        scan.usage_records.append(turn)
    model, cwd = transcript_facts([record])
    scan.model, scan.cwd = model or scan.model, cwd or scan.cwd
    if record.get("entrypoint") == "t3-code":
        scan.mentions.update(_UUID.findall(json.dumps(record)))
    kind = record.get("type")
    if kind == "custom-title" and isinstance(record.get("customTitle"), str):
        scan.title = record["customTitle"]
    elif kind == "user":
        if not scan.seen_user:
            scan.thread, scan.seen_user = t3_thread_of([record]), True
        if not scan.seen_prompt and not record.get("isMeta"):
            scan.first_line, scan.seen_prompt = first_prompt_line([record]), True


def _read_scan(path: Path) -> _Scan:
    """The transcript's facts, parsing only what was appended since the last call.

    A file that was replaced, cut short or rewritten is read again from the start. A last line with no
    newline yet is parsed on each call but not remembered, so it is counted once, when it is finished.
    Raises OSError like opening the file would.
    """
    scan = _SCANS.setdefault(str(path), _Scan())
    scan.seen = _scan_pass
    marker, lines, restarted = tail.advance(path, scan.marker)
    if restarted:
        scan = _SCANS[str(path)] = _Scan(seen=_scan_pass)
    for line in lines:
        _ingest(scan, line)
    scan.marker = marker
    if not marker.tail.strip():
        return scan
    probe = replace(scan, usage_records=list(scan.usage_records), mentions=set(scan.mentions))
    _ingest(probe, marker.tail)
    return probe


def _watched_files(roots: list[TreeNode]) -> list[Path]:
    """Every transcript on screen, plus the meta file of each subagent (it says when the subagent finished)."""
    files = []
    for node in roots:
        for row in (node.row, *(child.row for child in node.children)):
            if not row.path:
                continue
            files.append(Path(row.path))
            if row.agent_type and Path(row.path).parent.name == "subagents":
                files.append(Path(row.path).with_name(Path(row.path).stem + ".meta.json"))
    return files


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


def watch_snapshot(roots: list[TreeNode]) -> dict[Path, tuple[int, int] | None]:
    """What the last read saw of each file on screen: a transcript's size and mtime as it was read (so a line
    appended between the read and now still counts as a change), a meta file's as it is now."""
    snapshot = {}
    for path in _watched_files(roots):
        scan = _SCANS.get(str(path))
        marker = scan.marker if scan is not None else None
        snapshot[path] = (marker.size, marker.mtime_ns) if marker is not None else _file_stamp(path)
    return snapshot


def files_changed(seen: dict[Path, tuple[int, int] | None]) -> bool:
    """True when any file on screen differs from `seen`: one stat per file, so cheap enough to run every second.

    New files, and rows that are not on screen yet, are not noticed here: the periodic full rescan finds them.
    """
    return any(_file_stamp(path) != stamp for path, stamp in seen.items())


MIN_FULL_RESCAN_SECONDS = 10.0  # a full rescan caused by a usage fetch waits at least this long after the last one


def plan_refresh(
    *, last_full: float | None, now: float, every: float, new_fetch: bool, reload: bool, changed: bool
) -> str | None:
    """What the live view should redo this second: "full", "light" or None (nothing).

    A full rescan lists every project folder in every home and recalibrates, which is thousands of filesystem calls
    with a long history. It runs on the first frame, on `r`, every `every` seconds (--watch), and when usage was
    fetched again but not more often than MIN_FULL_RESCAN_SECONDS. A change to a transcript already on screen is
    a "light" refresh: the known files are stat-ed and re-read (only new lines are parsed), nothing else. A busy
    session therefore never forces a full rescan. `last_full` and `now` are monotonic seconds.
    """
    if last_full is None or reload:
        return "full"
    age = now - last_full
    if age >= every or (new_fetch and age >= MIN_FULL_RESCAN_SECONDS):
        return "full"
    return "light" if changed else None


def load_row(path: Path, now: datetime) -> SessionRow | None:
    """Build a row for a top-level session or a subagent. None if it has no usage records yet."""
    scan = _read_scan(path)
    state = _state_from_usage(scan.usage_records, now)
    if state is None:
        return None
    model, cwd = scan.model, scan.cwd

    if path.parent.name == "subagents":
        meta = read_meta(path)
        description = meta.get("description") if isinstance(meta.get("description"), str) else ""
        agent_type = meta.get("agentType") if isinstance(meta.get("agentType"), str) else ""
        running = (not meta["finished"]) if isinstance(meta.get("finished"), bool) else None
        return SessionRow(
            session_id=path.stem.removeprefix("agent-"),
            project=project_label(path.parents[2].name),
            title=description,
            path=str(path),
            state=state,
            parent_id=path.parents[1].name,
            agent_type=agent_type,
            running=running,
            model=model,
            cwd=cwd,
        )

    return SessionRow(
        session_id=path.stem,
        project=project_label(path.parent.name),
        title=expand_title(scan.title, scan.first_line),
        first_prompt=scan.first_line,
        path=str(path),
        state=state,
        parent_id=f"t3:{scan.thread}" if scan.thread else None,
        agent_type="T3 agent" if scan.thread else "",
        t3_threads=tuple(sorted(scan.mentions)),
        model=model,
        cwd=cwd,
    )


def _sort_key(row: SessionRow) -> tuple[int, int]:
    """Warm first, soonest to expire at the top; then cold, most recently expired first; no cache data last."""
    if row.state is None:
        return (2, 0)
    if row.state.warm:
        return (0, row.state.remaining_seconds)
    return (1, -row.state.remaining_seconds)


def build_tree(
    homes: Path | Iterable[Path],
    now: datetime,
    within_seconds: float,
    now_ts: float,
    t3_db: Path | None = None,
    found: Found | None = None,
) -> list[TreeNode]:
    """Recent sessions across all Claude homes as roots, with their subagents nested beneath.

    The same session can appear in more than one home, so each session and subagent is
    counted once, under the newest copy. Parents are looked up in every home.

    `found` is the result of an earlier `discover` (kept fresh with `Found.restat`): the homes are then not scanned
    again, so new transcripts show up at the next discover. Without it the homes are scanned here.
    """
    if isinstance(homes, Path):
        homes = [homes]
    homes = list(homes)
    global _scan_pass
    _scan_pass += 1

    found = found if found is not None else discover(homes, within_seconds, now_ts)
    top_candidates = [path for path, _ in found.top]
    sub_candidates = [path for path, _ in found.sub]

    nodes: dict[tuple[str, str], TreeNode] = {}
    for path in top_candidates:
        key = (path.parent.name, path.stem)
        if key in nodes:
            continue
        row = load_row(path, now)
        if row is not None:
            nodes[key] = TreeNode(row)

    orphans: list[TreeNode] = []
    seen_subagents: set[tuple[str, str, str]] = set()
    for path in sub_candidates:
        sub_key = (path.parents[2].name, path.parents[1].name, path.stem)
        if sub_key in seen_subagents:
            continue
        seen_subagents.add(sub_key)
        child_row = load_row(path, now)
        if child_row is None:
            continue
        parent_key = (path.parents[2].name, path.parents[1].name)
        if parent_key not in nodes:
            for home in homes:
                candidate = home / parent_key[0] / f"{parent_key[1]}.jsonl"
                if candidate.is_file():
                    parent_row = load_row(candidate, now)
                    if parent_row is not None:
                        nodes[parent_key] = TreeNode(parent_row)
                    break
        if parent_key in nodes:
            if not child_row.cwd:  # a subagent resumes through its parent, which knows the directory
                child_row = replace(child_row, cwd=nodes[parent_key].row.cwd)
            nodes[parent_key].children.append(TreeNode(child_row))
        else:
            orphans.append(TreeNode(child_row))  # no parent transcript with usage anywhere

    # Group T3-started sessions under a parent node for their thread. The thread lives in
    # T3 Code, not in ~/.claude, so its title comes from T3's state database.
    thread_members: dict[str, list[tuple[str, str]]] = {}
    for key, node in nodes.items():
        marker = node.row.parent_id
        if marker and marker.startswith("t3:"):
            thread_members.setdefault(marker, []).append(key)
    titles = t3_thread_titles(t3_db or DEFAULT_T3_DB, (m[3:] for m in thread_members))

    # A thread's own conversation can also be a transcript in the scanned homes: T3 writes its
    # messages into it, so it names the thread and carries the thread's title. Use it as the
    # group's parent (with its cache state) rather than showing the conversation twice.
    threads: dict[str, TreeNode] = {}
    for marker, keys in thread_members.items():
        thread_id = marker[3:]
        title = titles.get(thread_id, "")
        head_key = next(
            (
                key
                for key, node in nodes.items()
                if node.row.parent_id is None
                and thread_id in node.row.t3_threads
                and title
                # The head's own title may have been rebuilt from its first prompt (expand_title).
                and node.row.title in (title, expand_title(title, node.row.first_prompt))
            ),
            None,
        )
        if head_key is not None:
            head = nodes.pop(head_key)
            group = TreeNode(head.row, children=list(head.children))
        else:
            first = nodes[keys[0]].row
            group = TreeNode(
                SessionRow(
                    session_id=thread_id[:8],
                    project=first.project,
                    title=title or UNTITLED_THREAD,
                    path="",
                    state=None,
                    t3_threads=(thread_id,),  # lets a cut-short title be rebuilt from the thread's first message
                )
            )
        threads[marker] = group
        for key in keys:
            group.children.append(nodes.pop(key))

    # Forget transcripts that fell out of the window (or were deleted), so the cache cannot grow without bound.
    for stale in [key for key, scan in _SCANS.items() if scan.seen < _scan_pass]:
        del _SCANS[stale]

    roots = _prune_stale(list(nodes.values()) + orphans + list(threads.values()))
    roots = _expand_from_t3(roots, t3_db or DEFAULT_T3_DB)
    for node in roots:
        node.children.sort(key=lambda n: _sort_key(n.row))
    roots.sort(key=_group_key)
    return roots


STALE_AFTER_SECONDS = 3600  # cold caches expired for longer than this are not shown


def _is_stale(row: SessionRow) -> bool:
    return row.state is not None and not row.state.warm and -row.state.remaining_seconds > STALE_AFTER_SECONDS


def _prune_stale(roots: list[TreeNode]) -> list[TreeNode]:
    """Drop cold rows that expired over an hour ago. A group stays while any member is shown."""
    kept = []
    for node in roots:
        node.children = [child for child in node.children if not _is_stale(child.row)]
        if _is_stale(node.row) and not node.children:
            continue
        kept.append(node)
    return kept


def _group_key(node: TreeNode) -> tuple[int, int]:
    """A group sorts by its most urgent member, so a warm child lifts its parent."""
    return min([_sort_key(node.row)] + [_sort_key(child.row) for child in node.children])


def format_duration(seconds: int, *, exact: bool = False) -> str:
    """`3d 03h`, `1h 02m`, `5m`, `45s`. Seconds show only under a minute, where they carry information, so the
    text changes once a minute and the live view has nothing to redraw in between. `exact` keeps `2m 05s`."""
    seconds = abs(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours:02d}h"
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s" if exact else f"{minutes}m"
    return f"{secs}s"


def _subagent_title(row: SessionRow) -> str:
    label = f"{row.agent_type}: {row.title}" if row.agent_type and row.title else (row.title or row.agent_type)
    if row.running is True:
        label += " [running]"
    elif row.running is False:
        label += " [done]"
    return label


def _rgb(hex_colour: str) -> str:
    red, green, blue = (int(hex_colour[i : i + 2], 16) for i in (0, 2, 4))
    return f"\x1b[38;2;{red};{green};{blue}m"


# Cursor's Monokai palette, each colour pulled about 15% towards grey so it sits with
# Claude's dark mode rather than glowing. Monokai originals in the comments.
# The hex values are kept so --tmux can use the same colours in tmux's own #[fg=#rrggbb] syntax.
RED_HEX = "E0547F"
ORANGE_HEX = "E39A4F"
GREEN_HEX = "9DC55A"
GREY_HEX = "85816C"
RED = _rgb(RED_HEX)  # F92672 pink: under 10 minutes left, logged out
ORANGE = _rgb(ORANGE_HEX)  # FD971F: under 30 minutes left
GREEN = _rgb(GREEN_HEX)  # A6E22E: 30 minutes or more left, logged in
GREY = _rgb(GREY_HEX)  # 75715E comment grey, lifted a little to stay readable: expired, hints
BLUE = _rgb("6EC3D6")  # 66D9EF: section headings
PURPLE = _rgb("A68BE0")  # AE81FF: the title
YELLOW = _rgb("D6CD82")  # E6DB74: account names
DARK = _rgb("262624")  # Claude's dark background: text on a coloured pill
PILL_COLD_BG = "\x1b[48;2;58;57;53m"  # 3A3935: the COLD pill, a step lighter than the background
SELECT_BG = PILL_COLD_BG  # the same subtle step marks the selected row
BOLD = "\x1b[1m"
RESET = "\x1b[0m"
TITLE = "claude-watch"
WEEKLY_LABELS = ("Week", "Fable")  # plan usage windows that reset weekly


def _colour_for(state: CacheState | None) -> str | None:
    """Colour for a row's TIME and SESSION cells, by time left. None leaves the text uncoloured."""
    if state is None:
        return None
    if not state.warm:
        return GREY
    if state.remaining_seconds < 10 * 60:
        return RED
    if state.remaining_seconds < 30 * 60:
        return ORANGE
    return GREEN


def _paint(text: str, colour: str | None) -> str:
    return f"{colour}{text}{RESET}" if colour else text


_TMUX_HEX = {RED: RED_HEX, ORANGE: ORANGE_HEX, GREEN: GREEN_HEX, GREY: GREY_HEX}


# --- boxed layout -------------------------------------------------------------
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")  # CSI escapes: colours and cursor moves
SEPARATOR = object()  # a body entry for box(): a rule across the box


def terminal_width() -> int:
    """Columns of the terminal, read each time so a resize shows in --watch. Never under MIN_WIDTH."""
    return max(MIN_WIDTH, shutil.get_terminal_size((100, 24)).columns)


def _cell_width(char: str) -> int:
    """Terminal cells one character takes: 2 for wide (CJK, emoji), 0 for combining marks."""
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def visible_width(text: str) -> int:
    """Cells the text takes on screen, ignoring colour escapes."""
    return sum(_cell_width(char) for char in _ANSI.sub("", text))


def _tokens(text: str):
    """Yield (token, cells): each escape sequence whole with 0 cells, every other character on its own."""
    position = 0
    for match in _ANSI.finditer(text):
        for char in text[position : match.start()]:
            yield char, _cell_width(char)
        yield match.group(), 0
        position = match.end()
    for char in text[position:]:
        yield char, _cell_width(char)


def truncate(text: str, width: int) -> str:
    """Cut to `width` cells, ending in … when something was cut.

    Escapes are copied whole (never split), and a cut line ends with RESET so a colour
    opened before the cut cannot bleed into the box border or the next line. Text with
    no escapes gets none, so uncoloured output stays free of them.
    """
    if width <= 0:
        return ""
    if visible_width(text) <= width:
        return text
    kept: list[str] = []
    used = 0
    for token, cells in _tokens(text):
        if used + cells > width - 1:  # leave a cell for the …
            break
        kept.append(token)
        used += cells
    return "".join(kept) + "…" + (RESET if "\x1b" in text else "")


def pad(text: str, width: int, right: bool = False) -> str:
    """Truncate then pad with spaces to exactly `width` cells (padding is plain, so colour is applied after)."""
    text = truncate(text, width)
    fill = " " * (width - visible_width(text))
    return fill + text if right else text + fill


def _strip_heading(text: str) -> str:
    """Drop a leading Markdown heading marker ("# ", "## "): a prompt that opens with a heading becomes
    the session's title (in T3 Code too), and the marker is noise in a one-line table cell."""
    return re.sub(r"^#{1,6}\s+", "", text)


def _clean(text: str) -> str:
    """Replace control characters (newlines, escapes) in transcript text, so it cannot break the layout."""
    return "".join(" " if unicodedata.category(char) == "Cc" else char for char in text)


def box(title: str, right_note: str, body_lines: list, width: int, colour: bool = False) -> list[str]:
    """A rounded box whose top border carries the title and a right-aligned note.

        ╭─ Title ───────────── note ─╮
        │ body                       │
        ╰────────────────────────────╯

    Every returned line is exactly `width` cells. Body lines are truncated with … to fit;
    SEPARATOR draws a rule. Without colour the borders are ASCII (+ - |) and nothing is escaped.
    """
    h, v, top_left, top_right, bottom_left, bottom_right = (
        ("─", "│", "╭", "╮", "╰", "╯") if colour else ("-", "|", "+", "+", "+", "+")
    )

    def edge(text: str) -> str:
        return _paint(text, GREY) if colour else text

    title = truncate(title, max(width - 6, 0))
    title_width = visible_width(title)
    # Room for the note: the corner, "─ ", the title, " ", a fill dash, " ", " ─", the corner.
    room = width - 3 - title_width - 1 - 1 - 4
    note = truncate(right_note, room) if right_note and room >= 1 else ""
    tail = f" {note} {h}{top_right}" if note else top_right
    fill = max(1, width - 3 - title_width - 1 - visible_width(tail))
    lines = [edge(f"{top_left}{h} ") + (_paint(title, BOLD + BLUE) if colour else title) + edge(" " + h * fill + tail)]
    for line in body_lines:
        if line is SEPARATOR:
            lines.append(edge(f"{v} {h * (width - 4)} {v}"))
            continue
        # RESET before the right border: a body line that opened a colour must not tint it.
        lines.append(edge(v) + " " + pad(line, width - 4) + (RESET if colour else "") + " " + edge(v))
    lines.append(edge(bottom_left + h * (width - 2) + bottom_right))
    return lines


@dataclass(frozen=True)
class Layout:
    """What fits at one terminal width. Pick with layout_for(); the breakpoints are the *_MIN constants."""

    side_by_side: bool  # Plan usage and Sign-in share a row
    project_column: bool
    session_column: bool
    warmup_column: bool
    short_pill: bool  # STATE as W / C
    bar_cells: int  # usage bar width; 0 means no bar
    subtitle: bool  # banner subtitle


def layout_for(width: int) -> Layout:
    if width >= WIDE_MIN:
        return Layout(True, True, True, True, False, BAR_CELLS, True)
    if width >= FULL_MIN:
        return Layout(False, True, True, True, False, BAR_CELLS, True)
    if width >= MEDIUM_MIN:
        return Layout(False, False, True, True, False, 12, True)
    if width >= NARROW_MIN:
        return Layout(False, False, False, True, False, 8, False)
    return Layout(False, False, False, False, True, 0, False)


def _pill(state: CacheState | None, colour: bool, short: bool = False) -> str:
    """The STATE cell: WARM on the row's colour, COLD on a dim chip, or - without data.

    8 cells wide, or 2 (W / C) when `short`.
    """
    if short:
        if state is None:
            return f"{'-':<{COL_PILL_SHORT}}"
        letter = "W" if state.warm else "C"
        if not colour:
            return f"{letter:<{COL_PILL_SHORT}}"
        if state.warm:
            background = (_colour_for(state) or GREEN).replace("[38;", "[48;")
            return f"{background}{DARK}{letter}{RESET} "
        return f"{PILL_COLD_BG}{GREY}{letter}{RESET} "
    if state is None:
        return f"{'-':<8}"
    label = "WARM" if state.warm else "COLD"
    if not colour:
        return f"{label:<8}"
    if state.warm:
        background = (_colour_for(state) or GREEN).replace("[38;", "[48;")
        return f"{background}{DARK} {label} {RESET}  "
    return f"{PILL_COLD_BG}{GREY} {label} {RESET}  "


# Fixed column widths of the cache table; TITLE takes the rest of the box. TIME is wide enough for
# a cold "-20m 00s" plus the " ↓5m" TTL-drop flag.
COL_TIME, COL_STATE, COL_WARMUP, COL_PROJECT, COL_SESSION = 12, 8, 9, 12, 10
COL_PILL_SHORT = 2
TTL_DROP_FLAG = "↓5m"


def _lead_width(layout: Layout) -> int:
    """Cells taken by the columns left of PROJECT / SESSION / TITLE."""
    width = COL_TIME + (COL_PILL_SHORT if layout.short_pill else COL_STATE)
    return width + (COL_WARMUP + 2 if layout.warmup_column else 0)


def _fixed_columns(layout: Layout) -> int:
    return (
        _lead_width(layout)
        + (COL_PROJECT if layout.project_column else 0)
        + (COL_SESSION if layout.session_column else 0)
    )


def _short_tokens(count: int) -> str:
    """Token count in the short form used by the cold summary row: 1.2M, 340k, 85."""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1000:
        return f"{round(count / 1000)}k"
    return str(count)


def _fmt_percent(percent: float) -> str:
    """Share of the session as ≈0.4%, or <0.1% when it would round to nothing."""
    return "<0.1%" if percent < 0.05 else f"≈{percent:.1f}%"


def row_percent(row: SessionRow, cal: estimate.Calibration | None) -> float | None:
    """Estimated percent of the 5-hour session that re-warming this row's cache would cost, or None."""
    if row.state is None:
        return None
    return estimate.recache_percent(row.state.recache_tokens, row.state.ttl_seconds, row.model or None, cal)


def _warmup_text(row: SessionRow, cal: estimate.Calibration | None) -> str:
    """The WARM-UP cell: a percent of the session, or compact tokens while there is no calibration."""
    if row.state is None:
        return ""
    percent = row_percent(row, cal)
    return _short_tokens(row.state.recache_tokens) if percent is None else _fmt_percent(percent)


def _is_cold(row: SessionRow) -> bool:
    return row.state is not None and not row.state.warm


def _highlight(line: str, inner: int) -> str:
    """The selected row: a subtle background across the whole inner width.

    Colour resets inside the line would end the background, so each one starts it again.
    """
    padded = line + " " * max(inner - visible_width(line), 0)
    return SELECT_BG + padded.replace(RESET, RESET + SELECT_BG) + RESET


def _line(
    row: SessionRow,
    glyph: str | None,
    *,
    layout: Layout,
    title_width: int,
    colour: bool,
    cal: estimate.Calibration | None,
) -> str:
    """One table row. `glyph` is the branch glyph for a child, None for a top-level row."""
    state = row.state
    flag = bool(state and state.ttl_seconds == TTL_5M and state.previous_ttl_seconds == TTL_1H)
    if state is None:
        time_col = ""
    elif state.warm:
        # A blank where cold rows put their "-", so the digits of warm and cold rows line up.
        time_col = f" {format_duration(state.remaining_seconds)}"
    else:
        time_col = f"-{format_duration(state.remaining_seconds)}"
    paint = _colour_for(state) if colour else None
    if flag:
        gap = " " * max(COL_TIME - len(time_col) - 1 - len(TTL_DROP_FLAG), 0)
        time_cell = _paint(time_col, paint) + " " + _paint(TTL_DROP_FLAG, ORANGE if colour else None) + gap
    else:
        time_cell = _paint(pad(time_col, COL_TIME), paint)
    out = [time_cell, _pill(state, colour, layout.short_pill)]
    if layout.warmup_column:
        warmup = pad(_warmup_text(row, cal), COL_WARMUP, right=True)
        # Warm rows show what going cold would cost, so grey; cold rows show what is owed, so normal.
        out += [_paint(warmup, GREY if colour and state is not None and state.warm else None), "  "]
    title = _subagent_title(row) if row.parent_id and not row.parent_id.startswith("t3:") else row.title
    title = _clean(_strip_heading(title))
    grey = GREY if colour else None
    if layout.project_column:
        out.append(pad(_paint(glyph, grey) if glyph else _clean(row.project), COL_PROJECT))
    if layout.session_column:
        out.append(_paint(pad(row.session_id[:8], COL_SESSION), paint))
    if not layout.project_column:
        # No PROJECT column: a parent leads its title with the project, a child with its branch glyph.
        if glyph:
            out.append(_paint(glyph, grey) + " ")
            title_width -= visible_width(glyph) + 1
        else:
            title = f"{_clean(row.project)} · {title}" if title else _clean(row.project)
    out.append(truncate(title, max(title_width, 0)))
    return "".join(out).rstrip()


def _table_rows(
    roots: list[TreeNode],
    *,
    layout: Layout,
    inner: int,
    colour: bool,
    collapse_cold: bool,
    cal: estimate.Calibration | None,
    selected: str | None = None,
) -> list[str]:
    """The table rows. With `collapse_cold`, a parent's cold children (two or more) become one grey summary row."""
    rows: list[str] = []
    grey = GREY if colour else None
    title_width = max(inner - _fixed_columns(layout), 0)

    def render(row: SessionRow, glyph: str | None) -> str:
        line = _line(row, glyph, layout=layout, title_width=title_width, colour=colour, cal=cal)
        return _highlight(line, inner) if colour and selected is not None and row.session_id == selected else line

    for node in roots:
        rows.append(render(node.row, None))
        cold = [child for child in node.children if _is_cold(child.row)]
        shown: list = list(node.children)
        if collapse_cold and len(cold) >= 2:
            shown = [child for child in node.children if not _is_cold(child.row)]
            shown.append(cold)  # a list marks the summary row; it is always last
        for index, child in enumerate(shown):
            glyph = "└─" if index == len(shown) - 1 else "├─"
            if isinstance(child, list):
                percents = [row_percent(c.row, cal) for c in child]
                if cal is not None and None not in percents:
                    owed = _fmt_percent(sum(percents))
                else:
                    owed = _short_tokens(sum(c.row.state.recache_tokens for c in child))
                # Line the glyph up with the children's: under PROJECT, or at the title when that column is gone.
                lead = _lead_width(layout)
                if not layout.project_column and layout.session_column:
                    lead += COL_SESSION
                indent = " " * lead
                summary = f"{glyph}  +{len(child)} cold  {owed}"
                rows.append(_paint(indent + truncate(summary, max(inner - len(indent), 0)), grey))
            else:
                rows.append(render(child.row, glyph))
    return rows


def visible_roots(roots: list[TreeNode], hide_cold: bool) -> list[TreeNode]:
    """The tree with cold rows removed when `hide_cold`. A cold parent stays while one of its children is shown."""
    if not hide_cold:
        return roots
    kept = []
    for node in roots:
        children = [child for child in node.children if not _is_cold(child.row)]
        if children or not _is_cold(node.row):
            kept.append(TreeNode(node.row, children))
    return kept


def selectable_ids(roots: list[TreeNode], hide_cold: bool = False) -> list[str]:
    """Session ids of the rows on screen, top to bottom: what j/k step through."""
    return [
        row.session_id
        for node in visible_roots(roots, hide_cold)
        for row in (node.row, *(c.row for c in node.children))
    ]


def _legend(cal: estimate.Calibration | None, width: int) -> list[str]:
    """The legend under the cache box, wrapped to the width."""
    if cal is None:
        warmup = "WARM-UP = tokens a cold cache re-writes (no session usage to turn this into a percent yet)"
    else:
        warmup = (
            "WARM-UP ≈ share of the 5-hour session to re-warm "
            f"(estimated from {cal.turns} turns this window; assumes cost-weighted limits)"
        )
    version = f"v{__version__}"
    lines: list[str] = []
    for paragraph in (f"TIME = left until expiry · ├─ subagent · {TTL_DROP_FLAG} cache TTL dropped from 1h", warmup):
        # The first line is wrapped short enough to leave room for the version at its right end.
        wrap = max(width - 2 - (0 if lines else len(version) + 2), 10)
        lines += textwrap.wrap(paragraph, wrap, initial_indent="  ", subsequent_indent="    ")
    if lines and visible_width(lines[0]) + len(version) + 2 <= width:
        lines[0] += " " * (width - visible_width(lines[0]) - len(version)) + version
    return [truncate(line, width) for line in lines]


def render_tree(
    roots: list[TreeNode],
    now: datetime,
    colour: bool = False,
    width: int = 100,
    message: str | None = None,
    max_lines: int | None = None,
    *,
    cal: estimate.Calibration | None = None,
    layout: Layout | None = None,
    hide_cold: bool = False,
    selected: str | None = None,
    hints: tuple[str, ...] = (),
) -> str:
    """The Prompt cache box, its legend and key hints.

    Subagents and T3 thread members hang off their parent with ├─ / └─.

    `message` replaces the table (for example an unreadable --file); an empty window says so inside the box.
    `layout` defaults to the one for `width`. `cal` turns the WARM-UP column into a percent of the session
    (compact tokens without it). `hide_cold` drops cold rows, `selected` highlights one row by session id.

    `max_lines` (watch mode on a terminal) is the most lines the box, legend and hints may take. When the full
    table is taller, it shrinks in steps until it fits: cold subagent rows fold into one summary row per parent,
    then the key hints go, then the legend, then rows are cut from the bottom (the table is sorted most
    urgent first) behind a "more rows" note. The box stays closed and every line keeps the box width. Pure, so it
    needs no terminal to test.
    """
    layout = layout or layout_for(width)
    note = f"{now.strftime('%H:%M')} UTC"
    shown_roots = visible_roots(roots, hide_cold)
    if roots and not shown_roots and not message:
        message = "Every cache is cold (c shows them)."
    if message or not shown_roots:
        lines = box("Prompt cache", note, [message or "No sessions with cache activity in this window."], width, colour)
        # The key hints (and the ? help line) still show, so the keys stay findable when there are no rows.
        footer = [line for hint in hints for line in _wrap_hint(hint, width - 2)]
        if max_lines is None or len(lines) + len(footer) <= max_lines:
            lines += [_paint(truncate("  " + line, width), GREY if colour else None) for line in footer]
        return "\n".join(lines)
    inner = width - 4
    if layout.short_pill:
        header = f"{'TIME':<{COL_TIME}}{'S':<{COL_PILL_SHORT}}TITLE"
    else:
        header = f"{'TIME':<{COL_TIME}}{'STATE':<{COL_STATE}}"
        header += f"{'WARM-UP':>{COL_WARMUP}}  " if layout.warmup_column else ""
        header += f"{'PROJECT':<{COL_PROJECT}}" if layout.project_column else ""
        header += f"{'SESSION':<{COL_SESSION}}" if layout.session_column else ""
        header += "TITLE"
    grey = GREY if colour else None
    head: list = [_paint(header, grey), SEPARATOR]
    kwargs = dict(layout=layout, inner=inner, colour=colour, cal=cal, selected=selected)
    rows = _table_rows(shown_roots, collapse_cold=False, **kwargs)
    legend = _legend(cal, width)
    footer = [line for hint in hints for line in _wrap_hint(hint, width - 2)]
    overflow = 0

    def too_tall(rows: list, extra: int) -> bool:
        # Box lines: top border + head + rows + bottom border, plus whatever sits under the box.
        return max_lines is not None and len(head) + len(rows) + 2 + extra > max_lines

    # Fold cold subagents before dropping anything else: folding often frees enough room
    # to keep the key hints and legend, which were otherwise lost even with space to spare.
    if too_tall(rows, len(legend) + len(footer)):
        rows = _table_rows(shown_roots, collapse_cold=True, **kwargs)
        if too_tall(rows, len(legend) + len(footer)):
            footer = []  # then the key hints
            if too_tall(rows, len(legend)):
                legend = []  # then the legend
                if too_tall(rows, 0):
                    keep = max(max_lines - len(head) - 2 - 1, 0)  # one body line goes to the "more rows" note
                    overflow = len(rows) - keep
                    rows = rows[:keep]
    body = head + rows
    if overflow:
        body.append(_paint(f"… {overflow} more rows (enlarge the pane, or --hours to narrow)", grey))
    lines = box("Prompt cache", note, body, width, colour)
    lines += [_paint(truncate(line, width), grey) for line in legend]
    lines += [_paint(truncate("  " + line, width), grey) for line in footer]
    return "\n".join(lines)


def _wrap_hint(hint: str, width: int) -> list[str]:
    """A key-hint line wrapped to `width` cells between its " · " items, so no key is cut off a narrow pane.

    An item wider than the pane on its own is word-wrapped.
    """
    if width <= 0 or visible_width(hint) <= width:
        return [hint]
    lines: list[str] = []
    current = ""
    for item in hint.split(" · "):
        pieces = textwrap.wrap(item, width) if visible_width(item) > width else [item]
        for piece in pieces:
            joined = f"{current} · {piece}" if current else piece
            if current and visible_width(joined) > width:
                lines.append(current)
                current = piece
            else:
                current = joined
    if current:
        lines.append(current)
    return lines


def render_title(colour: bool = False, width: int = 100, now: datetime | None = None, right: str | None = None) -> str:
    """The banner at the top of the screen, with `right` right-aligned, else the local time when `now` is given.

    The subtitle goes below MEDIUM_MIN columns.
    """
    subtitle = "Claude prompt cache · plan usage · sign-in" if layout_for(width).subtitle else ""
    clock = right if right is not None else now.astimezone().strftime("%H:%M") if now is not None else ""
    full = f"◆ {TITLE}  {subtitle}" if subtitle else f"◆ {TITLE}"
    left = truncate(full, max(width - len(clock) - 1, 0))
    gap = " " * max(width - visible_width(left) - len(clock), 1) if clock else ""
    if not colour:
        return f"{left}{gap}{clock}".rstrip()
    if visible_width(left) < len(full):
        return f"{PURPLE}{left}{RESET}{gap}{GREY}{clock}{RESET}"  # cut short: one colour, no cut escapes
    words = f"  {GREY}{subtitle}{RESET}" if subtitle else ""
    return f"{PURPLE}◆ {BOLD}{TITLE}{RESET}{words}{gap}{GREY}{clock}{RESET}"


SIGN_IN_RED = 3 * 86400  # the CLI says sign-in can end up to 3 days before loginExpiresAt
SIGN_IN_ORANGE = 7 * 86400


def _sign_in_colour(remaining_seconds: int) -> str | None:
    """Colour for time left on a sign-in: red under 3 days, orange under a week, else green."""
    if remaining_seconds < SIGN_IN_RED:
        return RED
    if remaining_seconds < SIGN_IN_ORANGE:
        return ORANGE
    return GREEN


_LEADING_ESCAPES = re.compile(r"^(?:\x1b\[[0-9;]*m)+")


def _split_part(part: str, room: int) -> list[str]:
    """A too-wide Sign-in part as pieces of at most `room` cells, broken at spaces.

    A part is painted as a whole (one leading colour, one RESET), so each piece is re-painted with
    the leading colour rather than cutting an escape sequence in half.
    """
    match = _LEADING_ESCAPES.match(part)
    lead = match.group(0) if match else ""
    plain = re.sub(r"\x1b\[[0-9;]*m", "", part)
    if part.count("\x1b[") > (2 if lead else 0):
        return [truncate(part, room)]  # several colours inside (the "ends … (in …)" part): never split mid-colour
    pieces: list[str] = []
    current = ""
    for word in plain.split(" "):
        if current and visible_width(current) + 1 + visible_width(word) <= room:
            current += " " + word
        else:
            if current:
                pieces.append(current)
            current = word if visible_width(word) <= room else truncate(word, room)
    if current:
        pieces.append(current)
    return [f"{lead}{piece}{RESET}" if lead else piece for piece in pieces]


def _wrap_auth_row(mark: str, home: str, parts: list[str], inner: int | None) -> list[str]:
    """One Sign-in entry as rows: the mark and home column, then the parts joined with " · ".

    A row is never cut to fit. Parts that do not fit move to continuation rows, indented to start
    under the email (after the home column). A part longer than the whole space (the `run:` command
    on a narrow screen) breaks at its spaces, each piece keeping the part's colour; only a single word
    longer than the space is truncated. `inner` None means no limit.
    """
    prefix = f"{mark} {home}"
    if inner is None:
        return [prefix + " · ".join(parts)]
    indent = visible_width(prefix)
    room = max(inner - indent, 1)
    rows: list[str] = []
    current = ""
    # (text, joinable): pieces of a part that had to break get rows of their own, so a command such
    # as `run: CLAUDE_CONFIG_DIR=… claude auth login` reads top to bottom instead of trailing "run:".
    pieces: list[tuple[str, bool]] = []
    for part in parts:
        if visible_width(part) > room:
            pieces += [(piece, False) for piece in _split_part(part, room)]
        else:
            pieces.append((part, True))
    for part, joinable in pieces:
        if joinable and current and visible_width(current) + 3 + visible_width(part) <= room:
            current += " · " + part
        else:
            if current:
                rows.append(current)
            current = part
            if not joinable:
                rows.append(current)
                current = ""
    if current or not rows:
        rows.append(current)
    return [prefix + rows[0]] + [" " * indent + row for row in rows[1:]]


def render_auth(
    logins: list[claude_auth.Login],
    now: datetime,
    colour: bool = False,
    inner: int | None = None,
) -> list[str]:
    """Body rows for the Sign-in box, one entry per Claude home in the style of `gh auth status`:
    a tick or a cross, then details.

    Nothing is dropped at any width: `inner` is the box's inner width: an entry that is wider wraps
    onto continuation rows (see _wrap_auth_row).
    """
    lines: list[str] = []
    width = max((len(claude_auth.tilde(login.home)) for login in logins), default=0) + 2
    same = claude_auth.duplicates(logins)

    def paint(text: str, tint: str | None) -> str:
        return _paint(text, tint if colour else None)

    for login in logins:
        home = f"{claude_auth.tilde(login.home):<{width}}"
        # The hint stays short enough for one row; a click on it adds --email for the remembered account.
        hint = paint(f"run: {claude_auth.login_command(login.home)}", GREY)
        if login.home in same:
            # Two homes on one account is almost always a mistaken sign-in (the browser was signed in to the
            # other account). Say so, with how to sign this one out.
            first = claude_auth.tilde(same[login.home])
            fix = f"CLAUDE_CONFIG_DIR={claude_auth.tilde(login.home)} claude auth logout"
            parts = [
                paint(login.email, YELLOW),
                paint(f"same account as {first}", ORANGE),
                paint(f"sign out: {fix}", GREY),
            ]
            lines += _wrap_auth_row(paint("!", ORANGE), home, parts, inner)
            continue
        tick, cross, bang = paint("✓", GREEN), paint("✗", RED), paint("!", ORANGE)
        email = [paint(login.email, YELLOW)] if login.email else []
        if login.error:
            lines += _wrap_auth_row(bang, home, [login.error], inner)
        elif login.expired:
            lines += _wrap_auth_row(cross, home, email + [paint("sign-in expired", RED), hint], inner)
        elif not login.logged_in:
            known = [paint(login.known_email, YELLOW)] if login.known_email else []
            lines += _wrap_auth_row(cross, home, known + [paint("not logged in", RED), hint], inner)
        elif login.expires_at is None:
            details = email + ([login.plan] if login.plan else []) + ["end of sign-in not reported"]
            lines += _wrap_auth_row(tick, home, details, inner)
        else:
            remaining = int((login.expires_at - now).total_seconds())
            if remaining <= 0:
                details = email + ([login.plan] if login.plan else [])
                parts = details + [paint(f"sign-in ended {format_duration(remaining)} ago", RED), hint]
                lines += _wrap_auth_row(cross, home, parts, inner)
                continue
            tint = _sign_in_colour(remaining)
            parts = email + ([login.plan] if login.plan else [])
            parts.append(f"ends {_when(login.expires_at, now)} " + paint(f"(in {format_duration(remaining)})", tint))
            if remaining < SIGN_IN_ORANGE:
                parts.append(hint)  # renewing early resets the clock
            lines += _wrap_auth_row(tick, home, parts, inner)
    return lines


def auth_to_dict(logins: list[claude_auth.Login]) -> list[dict]:
    return [
        {
            "home": str(login.home),
            "logged_in": login.logged_in,
            "email": login.email,
            "plan": login.plan,
            "expires_at": login.expires_at.isoformat() if login.expires_at else None,
            "error": login.error or None,
            "expired": login.expired,
        }
        for login in logins
    ]


def window_title(roots: list[TreeNode]) -> str:
    """Terminal title: the tool's name and the soonest warm cache, so a background tab still says it."""
    warm = [
        node.row.state.remaining_seconds
        for root in roots
        for node in [root, *root.children]
        if node.row.state is not None and node.row.state.warm
    ]
    if not warm:
        return f"{TITLE} · all cold"
    return f"{TITLE} · {format_duration(min(warm))} warm"


def _when(moment: datetime, now: datetime) -> str:
    """A reset time in local time, with the day only when it is not today."""
    local = moment.astimezone()
    if local.date() == now.astimezone().date():
        return local.strftime("%H:%M")
    return local.strftime("%a %H:%M")


def _usage_colour(percent: float | None) -> str | None:
    """Session usage colour: red over 90%, orange over 70%, green otherwise."""
    if percent is None:
        return None
    if percent > 90:
        return RED
    if percent > 70:
        return ORANGE
    return GREEN


def _week_countdown_colour(remaining_seconds: int) -> str | None:
    """Colour for a weekly window's time left: red under 12 hours, orange under 2 days, otherwise none."""
    if remaining_seconds < 12 * 3600:
        return RED
    if remaining_seconds < 2 * 86400:
        return ORANGE
    return None


def _usage_note(view: plan_usage.UsageView, now: datetime, interval: int) -> str:
    """The Plan usage box's right note: when it was fetched and when the next fetch is due."""
    if view.source and view.fetched_at is not None:
        return f"{view.source} {_clock(view.fetched_at)}"
    # While backing off after a 429 or an error, the next fetch is the retry time, not fetched + interval.
    if view.retry_at is not None and view.retry_at > now:
        due, label = view.retry_at, "retry"
    elif view.fetched_at is not None:
        due, label = view.fetched_at + timedelta(seconds=interval), "next"
    else:
        return "not fetched yet · refreshes on the next poll"
    left = math.ceil((due - now).total_seconds())  # rounded up, so it never reads 0s before it is due
    upcoming = f"{label} {_clock(due)} ({format_duration(left)})" if due > now else "refresh due now"
    fetched = f"fetched {_clock(view.fetched_at)}" if view.fetched_at is not None else "not fetched yet"
    return f"{fetched} · {upcoming}"


BAR_CELLS = 20


def _usage_bar(percent: float | None, colour: bool, cells: int = BAR_CELLS) -> str:
    """A `cells`-wide bar. Colour: a thin heavy line, half-cell steps, fill in the usage colour, rest grey.

    Thin line glyphs (━ ╸ ─), not full-height blocks: stacked Session / Fable / Week bars made of blocks
    touch vertically and merge into one slab. Without colour there are no partial cells, so the bar is
    whole `#` and `.`.
    """
    fraction = min(max(percent or 0, 0), 100) / 100
    if not colour:
        filled = round(fraction * cells)
        return "#" * filled + "." * (cells - filled)
    whole, half = divmod(round(fraction * cells * 2), 2)
    fill = "━" * whole + ("╸" if half else "")
    rest = "─" * (cells - len(fill))
    return (_paint(fill, _usage_colour(percent)) if fill else "") + _paint(rest, GREY)


# Window lengths, and how much of a window must have passed before a pace projection means anything.
WINDOW_LENGTH = {"Session": timedelta(hours=5), "Week": timedelta(days=7), "Fable": timedelta(days=7)}
PACE_MIN_ELAPSED = {"Session": timedelta(minutes=15), "Week": timedelta(hours=6), "Fable": timedelta(hours=6)}


@dataclass(frozen=True)
class Pace:
    projected: float  # percent used at reset if the rate so far holds
    hits_at: datetime | None  # when it reaches 100%, only when that is before the reset


def project_pace(window: plan_usage.Window, now: datetime) -> Pace | None:
    """Linear projection of a window's usage to its reset, from the time elapsed so far.

    None when the window is unknown, too young (see PACE_MIN_ELAPSED), already over or at 100%, or has reset.
    """
    length = WINDOW_LENGTH.get(window.label)
    if length is None or window.used is None or window.resets_at is None or window.used >= 100:
        return None
    start = window.resets_at - length
    elapsed = now - start
    if elapsed < PACE_MIN_ELAPSED[window.label] or elapsed >= length:
        return None
    projected = window.used * length / elapsed
    hits_at = start + elapsed * (100 / window.used) if projected > 100 and window.used > 0 else None
    return Pace(projected, hits_at)


def _pace_text(pace: Pace | None, now: datetime, colour: bool) -> str:
    if pace is None:
        return ""
    if pace.hits_at is not None:
        return _paint(f"hits 100% ~{_when(pace.hits_at, now)}", RED if colour else None)
    return _paint(f"pace {pace.projected:.0f}%", (GREEN if pace.projected < 90 else ORANGE) if colour else None)


def usage_body(view: plan_usage.UsageView, now: datetime, colour: bool, layout: Layout, inner: int) -> list[str]:
    """Body rows of the Plan usage box: a bar, percent used, when each window resets and the pace projection.

    When a row is wider than `inner`, the countdown goes first, then the pace, before anything is cut mid-word.
    """
    body: list[str] = []
    order = {"Session": 0, "Fable": 1, "Week": 2}  # Fable sits under the session line
    for window in sorted(view.windows, key=lambda w: order.get(w.label, 9)):
        percent = f"{window.used:.0f}%" if window.used is not None else "n/a"
        paint = _usage_colour(window.used) if colour else None
        # Two spaces between the label column and the bar; without a bar the label column stays 8 wide.
        lead = (
            f"{window.label:<7}  {_usage_bar(window.used, colour, layout.bar_cells)}  "
            if layout.bar_cells
            else f"{window.label:<8}"
        )
        base = f"{lead}{_paint(f'{percent:>4}', paint)}  "
        countdown = ""
        if window.resets_at is not None:
            resets = f"resets {_when(window.resets_at, now):<9}"
            remaining = int((window.resets_at - now).total_seconds())
            if remaining > 0:
                # Weekly windows (Week, Fable) colour their countdown as the week runs out.
                countdown_paint = (
                    _week_countdown_colour(remaining) if colour and window.label in WEEKLY_LABELS else None
                )
                text = f"in {format_duration(remaining)}"
                countdown = "  " + _paint(text, countdown_paint)
                countdown += " " * (10 - len(text))  # the pace column lines up under every row
        else:
            resets = "reset time not available"
        projection = project_pace(window, now)
        pace = _pace_text(projection, now, colour)
        pace = f"  {pace}" if pace else ""
        line = base + resets + countdown + pace
        if visible_width(line.rstrip()) > inner:
            line = base + resets + pace
            if visible_width(line.rstrip()) > inner:
                # A projected overrun is the one warning on this row, so it outranks the reset time.
                overrun = projection is not None and projection.hits_at is not None
                line = base + pace.lstrip() if overrun else base + resets
        body.append(line.rstrip())
    if view.warning:
        body.append(_paint(view.warning, ORANGE if colour else None))
    return body


def _own_home() -> Path:
    """The home of this process's own account, whose Plan usage box comes first."""
    account = plan_usage.current_account()
    return Path(account) if account else claude_auth.DEFAULT_CONFIG


USAGE_TITLE = "Plan usage"
# After a click starts a sign-in, that one home's sign-in is re-read this often (one `claude auth status`) until it
# is signed in or AUTH_FAST_WINDOW seconds pass, so its row turns green soon after the login finishes.
AUTH_FAST_SECONDS = 20
AUTH_FAST_WINDOW = 600
PROMPT_DELAY_LIMIT = 9999  # minutes: a typed interval is capped here
# How often --watch re-reads the other accounts' usage (cache files; a request only when one is due).
OTHERS_POLL_SECONDS = 15


def usage_boxes(
    view: plan_usage.UsageView, others: list[plan_usage.AccountUsage] | None
) -> list[tuple[str, plan_usage.UsageView]]:
    """(box title, view) per account: this process's own first, then each other signed-in account.

    Every account gets the same Plan usage box. Alone, its title is just "Plan usage"; with others, each title
    adds the account's home as the Sign-in box names it, so the boxes can be told apart.
    """
    if not others:
        return [(USAGE_TITLE, view)]
    accounts = [(_own_home(), view)] + [(account.home, account.view) for account in others]
    return [(f"{USAGE_TITLE} · {claude_auth.tilde(home)}", shown) for home, shown in accounts]


def render_usage(
    view: plan_usage.UsageView,
    now: datetime,
    interval: int,
    colour: bool = False,
    width: int = 100,
    layout: Layout | None = None,
    others: list[plan_usage.AccountUsage] | None = None,
) -> list[str]:
    """The Plan usage box: a bar, percent used and when each window resets, as in the app's usage page.

    One box per account (see usage_boxes), stacked. `layout` defaults to the one for `width`; side by side
    the box is narrower than the screen, so the caller passes the screen's layout.
    """
    layout = layout or layout_for(width)
    lines: list[str] = []
    for title, shown in usage_boxes(view, others):
        body = usage_body(shown, now, colour, layout, width - 4)
        lines += box(title, _usage_note(shown, now, interval), body, width, colour)
    return lines


def _clock(moment: datetime) -> str:
    return moment.astimezone().strftime("%H:%M")


def accounts_to_dict(others: list[plan_usage.AccountUsage]) -> list[dict]:
    """Per-account usage for the accounts other than the endpoint one: the usage dict plus the home path."""
    return [{"home": str(account.home), **usage_to_dict(account.view)} for account in others]


def usage_to_dict(view: plan_usage.UsageView) -> dict:
    return {
        "fetched_at": view.fetched_at.isoformat() if view.fetched_at else None,
        "source": view.source,
        "warning": view.warning,
        "windows": [
            {
                "label": w.label,
                "used_percent": w.used,
                "resets_at": w.resets_at.isoformat() if w.resets_at else None,
            }
            for w in view.windows
        ],
    }


def node_to_dict(node: TreeNode, cal: estimate.Calibration | None = None) -> dict:
    data = asdict(node.row)
    data.pop("first_prompt")  # working data for title rebuilding, not output
    if data["state"] is not None:
        data["state"]["recache_percent"] = row_percent(node.row, cal)  # null without a calibration
    data["subagents"] = [node_to_dict(child, cal) for child in node.children]
    return data


def calibration_to_dict(cal: estimate.Calibration | None) -> dict | None:
    if cal is None:
        return None
    return {
        "cost_per_percent": cal.cost_per_percent,
        "window_cost": cal.window_cost,
        "session_used_percent": cal.used_percent,
        "turns": cal.turns,
        "unknown_models": list(cal.unknown_models),
    }


def _retick_roots(roots: list[TreeNode], now: datetime) -> list[TreeNode]:
    """Recompute time left for cached rows from their stored expiry, without reading transcripts."""

    def tick(node: TreeNode) -> TreeNode:
        state = node.row.state
        if state is not None:
            remaining = int(parse_ts(state.expires_at).timestamp() - now.timestamp())
            state = replace(state, remaining_seconds=remaining, warm=remaining > 0)
        return TreeNode(replace(node.row, state=state), [tick(child) for child in node.children])

    ticked = _prune_stale([tick(node) for node in roots])
    for node in ticked:
        node.children.sort(key=lambda n: _sort_key(n.row))
    ticked.sort(key=_group_key)
    return ticked


# --- watch mode: key handling, alerts, frame ---------------------------------
KEY_HINT = "q quit · r re-read · c {cold} cold · j/k select · y copy resume · ? help"
HELP_LINE = (
    "q/esc quit · r re-read transcripts and sign-in now · c hide or show cold rows · "
    "j/k or ↑/↓ move the highlight · y copy `cd <dir> && claude --resume <id>` for the highlighted row "
    "(a subagent copies its parent session) · click a sign-in's `run:` hint to run it in a new pane · "
    "U check for an update and restart into it"
)
ALERT_SECONDS = 10  # how long an alert stays on the line under the title
COPY_SECONDS = 4


@dataclass(frozen=True)
class ViewState:
    """What the keys control.

    handle_key returns a new one; the watch loop acts on the one-shot flags and clears them.
    """

    hide_cold: bool = False
    selected: str | None = None  # session id of the highlighted row; ids survive re-sorting, indexes would not
    move: int = 0  # pending j/k steps, applied against the visible rows by resolve_selection
    show_help: bool = False
    quit: bool = False
    reload: bool = False  # re-read transcripts and sign-in now
    copy: bool = False  # copy the selected row's resume command
    click: tuple[int, int] | None = None  # a left click: (column, row), 1-based
    prompt: Prompt | None = None  # a question on the line under the title, answered with keys
    answer: int | None = None  # one-shot: the minutes the prompt was answered with
    declined: bool = False  # one-shot: the prompt was answered no
    update: bool = False  # one-shot: look for an update and restart into it (U)


@dataclass(frozen=True)
class Prompt:
    """A yes / no / value question: Y or Enter takes `default` (or what was typed), N or Esc declines."""

    question: str
    default: int  # minutes
    typed: str = ""

    def line(self) -> str:
        return f"{self.question} [Y/n/minutes]: {self.typed}_"


def _prompt_key(state: ViewState, prompt: Prompt, key: str) -> ViewState:
    """Keys while a prompt is up: digits type a value, Y/Enter accept, N/Esc decline, q still quits."""
    if key in ("y", "Y", "\n", "\r"):
        minutes = int(prompt.typed) if prompt.typed else prompt.default
        return replace(state, prompt=None, answer=minutes)
    if key in ("n", "N", "esc"):
        return replace(state, prompt=None, declined=True)
    if key == "q":
        return replace(state, quit=True)
    if key.isdigit() and len(prompt.typed) < 4:
        return replace(state, prompt=replace(prompt, typed=prompt.typed + key))
    if key in ("\x7f", "\b"):
        return replace(state, prompt=replace(prompt, typed=prompt.typed[:-1]))
    return state


def handle_key(state: ViewState, key: str | None) -> ViewState:
    """The state after one key press. Pure: the loop does the I/O the flags ask for. Unknown keys change nothing."""
    if key is not None and key.startswith("click:"):
        _, column, row = key.split(":")
        return replace(state, click=(int(column), int(row)))
    if state.prompt is not None and key is not None:
        return _prompt_key(state, state.prompt, key)
    if key in ("q", "esc"):
        return replace(state, quit=True)
    if key == "r":
        return replace(state, reload=True)
    if key == "c":
        return replace(state, hide_cold=not state.hide_cold)
    if key in ("j", "down"):
        return replace(state, move=state.move + 1)
    if key in ("k", "up"):
        return replace(state, move=state.move - 1)
    if key == "y":
        return replace(state, copy=True)
    if key == "?":
        return replace(state, show_help=not state.show_help)
    if key == "U":
        return replace(state, update=True)
    return state


def resolve_selection(state: ViewState, ids: list[str]) -> ViewState:
    """Apply pending j/k steps to the rows on screen. A selection that is gone falls back to the first row."""
    if not ids:
        return replace(state, selected=None, move=0)
    index = ids.index(state.selected) if state.selected in ids else 0
    index = min(max(index + state.move, 0), len(ids) - 1)
    return replace(state, selected=ids[index], move=0)


def find_row(roots: list[TreeNode], session_id: str | None) -> SessionRow | None:
    for node in roots:
        for row in (node.row, *(child.row for child in node.children)):
            if row.session_id == session_id:
                return row
    return None


def resume_command(row: SessionRow) -> str | None:
    """`cd <cwd> && claude --resume <session id>`; a subagent resumes its parent.

    None when the row has no transcript.
    """
    if not row.path or not row.cwd:
        return None
    parent = row.parent_id if row.parent_id and not row.parent_id.startswith("t3:") else None
    return f"cd {shlex.quote(row.cwd)} && claude --resume {parent or row.session_id}"


@dataclass(frozen=True)
class Flash:
    """A message on the line under the title."""

    text: str
    colour: str


def start_login(login: claude_auth.Login, logins: list[claude_auth.Login]) -> Flash:
    """Open `claude auth login` for this home in a new pane of this terminal; else copy the command. The message."""
    name = claude_auth.tilde(login.home)
    email = login.known_email or login.email
    # Accounts other homes are signed in to: a login that lands on one of them is signed straight out again.
    taken = [
        (key[0], key[1], claude_auth.tilde(other.home))
        for other in logins
        if other.home != login.home and (key := claude_auth.account_key(other)) is not None
    ]
    argv = launch.login_argv(login.home, email)
    where = launch.open_in_terminal(argv, Path.home(), f"sign in {name}", after=launch.guard_argv(login.home, taken))
    if where is not None:
        return Flash(f"signing in {name} in a new {where} pane", GREEN)
    command = claude_auth.login_hint(login)
    if term.copy_to_clipboard(command):
        return Flash(f"copied `{command}`: no pane could be opened here, paste it in a terminal", ORANGE)
    return Flash(f"could not open a pane or copy; run `{command}`", ORANGE)


def long_backoff_question(
    view: plan_usage.UsageView | None, others: list[plan_usage.AccountUsage], interval: int
) -> Prompt | None:
    """Offer a longer usage interval when any account is in a 429 wait of LONG_BACKOFF or more, else None.

    The back-off itself carries on without an answer; this only asks whether to poll less often from now on.
    """
    accounts = ([(claude_auth.tilde(_own_home()), view)] if view is not None else []) + [
        (claude_auth.tilde(account.home), account.view) for account in others
    ]
    for name, shown in accounts:
        if shown.backoff is not None and shown.backoff >= plan_usage.LONG_BACKOFF:
            minutes = max(interval // 60, 1)
            return Prompt(
                f"{name} usage is rate limited, waiting {format_duration(shown.backoff)}. "
                f"Ask for usage every {minutes * 2}m instead of {minutes}m?",
                minutes * 2,
            )
    return None


def login_at(frame: str, column: int, row: int, logins: list[claude_auth.Login]) -> claude_auth.Login | None:
    """The sign-in whose `run: <login command>` hint is under a click at (column, row), 1-based cells, or None.

    The hint is found in the frame as drawn, so it works wherever the Sign-in box sits. A hint cut short by a
    narrow box still matches the home whose command it starts. The click must land on the hint's text.
    """
    lines = _ANSI.sub("", frame).split("\n")
    if not 1 <= row <= len(lines):
        return None
    line = lines[row - 1]
    commands = {claude_auth.login_command(login.home): login for login in logins}
    start = line.find("run: ")
    while start != -1:
        shown = line[start + 5 :].split(" │")[0].split(" |")[0].rstrip().rstrip("…")
        first = visible_width(line[:start]) + 1
        last = first + visible_width("run: " + shown) - 1
        if first <= column <= last and shown:
            matches = [login for command, login in commands.items() if command.startswith(shown) or shown == command]
            if len(matches) == 1:
                return matches[0]
        start = line.find("run: ", start + 1)
    return None


def alert_rows(roots: list[TreeNode], cal: estimate.Calibration | None) -> list[claude_alerts.RowInfo]:
    """Alerter input for every top-level session and subagent that has cache data."""
    infos = []
    for node in roots:
        for row in (node.row, *(child.row for child in node.children)):
            state = row.state
            if state is None:
                continue
            is_agent = bool(row.parent_id and not row.parent_id.startswith("t3:"))
            infos.append(
                claude_alerts.RowInfo(
                    session_id=row.session_id,
                    title=(_subagent_title(row) if is_agent else row.title) or row.session_id[:8],
                    project=row.project,
                    expires_at=parse_ts(state.expires_at),
                    warm=state.warm,
                    recache_tokens=state.recache_tokens,
                    recache_percent=row_percent(row, cal),
                    ttl_seconds=state.ttl_seconds,
                    previous_ttl_seconds=state.previous_ttl_seconds,
                )
            )
    return infos


def calibrate_session(
    view: plan_usage.UsageView | None, homes: Iterable[Path], now: datetime
) -> estimate.Calibration | None:
    """Cost of one percent of the session limit, from the Session window in `view` and the transcripts."""
    window = next((w for w in view.windows if w.label == "Session"), None) if view is not None else None
    if window is None:
        return None
    return estimate.calibrate(list(homes), window.used, window.resets_at, now)


def compose_frame(
    *,
    now: datetime,
    width: int,
    colour: bool,
    roots: list[TreeNode],
    view: plan_usage.UsageView | None = None,
    others: list[plan_usage.AccountUsage] | None = None,
    usage_interval: int = plan_usage.DEFAULT_INTERVAL,
    logins: list[claude_auth.Login] | None = None,
    error: str | None = None,
    cal: estimate.Calibration | None = None,
    height: int | None = None,
    ui: ViewState | None = None,
    flash: Flash | None = None,
) -> str:
    """The whole screen at `width` columns: title, alert line, Plan usage, Sign-in, Prompt cache, legend, key hints.

    Pure, so every breakpoint can be tested with an explicit width. `height` (a live terminal) fits the frame
    to the pane: only the cache box shrinks, and the frame is cut to `height` lines as a last resort. `ui`
    adds the key hints and the selection; `logins` None leaves out the Sign-in box, `view` None the usage box.
    """
    layout = layout_for(width)
    others = others or []
    # Top right: the usage poll interval while usage is shown (the cache box keeps the clock), else the time.
    poll = f"poll {format_duration(usage_interval)}" if view is not None else None
    parts = [render_title(colour, width, now, poll), ""]  # a blank line under the banner
    if flash is not None:
        parts.append(_paint(truncate(flash.text, width), flash.colour if colour else None))
    auth_inner = width - 4
    if layout.side_by_side and view is not None and logins is not None:
        # Usage and Sign-in joined line by line. The usage boxes get the width their rows and top-border notes
        # need and Sign-in gets the rest, so Sign-in wraps as little as possible; usage never gives up more than
        # it must (Sign-in keeps at least MIN_AUTH_BOX).
        accounts = usage_boxes(view, others)
        notes = [_usage_note(shown, now, usage_interval) for _title, shown in accounts]
        # Room for each box's top border: its title, its note and the border's own cells.
        heads = max(
            visible_width(title) + visible_width(note) + 9 for (title, _), note in zip(accounts, notes, strict=True)
        )
        # The usage bars may shrink (down to 12 cells) to give Sign-in room: keep the widest bar that
        # leaves Sign-in with its fewest rows, so a login command isn't broken while bar cells are spare.
        options = []
        for cells in sorted({layout.bar_cells, min(16, layout.bar_cells), min(12, layout.bar_cells)}, reverse=True):
            trial = replace(layout, bar_cells=cells)
            rows = [row for _title, shown in accounts for row in usage_body(shown, now, colour, trial, width)]
            natural = max((visible_width(row) for row in rows), default=0)
            split = min(max(natural + 4, heads), width - MIN_AUTH_BOX)
            options.append((len(render_auth(logins, now, colour, width - split - 4)), -cells, trial, split))
        _, _, layout, left = min(options, key=lambda option: option[:2])
        right = width - left
        auth_rows = render_auth(logins, now, colour, right - 4)
        auth_rows += [""] * max(MIN_AUTH_ROWS - len(auth_rows), 0)
        # Two columns: the first usage boxes on the left, Sign-in and the remaining usage boxes on the right. The
        # split leaves the least empty space (ties keep more on the left).
        heights = [len(usage_body(shown, now, colour, layout, left - 4)) + 2 for _title, shown in accounts]
        auth_height = len(auth_rows) + 2
        keep = min(
            range(1, len(accounts) + 1),
            key=lambda k: (abs(sum(heights[:k]) - auth_height - sum(heights[k:])), -k),
        )
        columns: list[list[tuple[str, str, list[str], int]]] = [[], []]
        for index, ((title, shown), note) in enumerate(zip(accounts, notes, strict=True)):
            cell = left if index < keep else right
            columns[index >= keep].append((title, note, usage_body(shown, now, colour, layout, cell - 4), cell))
        columns[1].insert(0, ("Sign-in", "", auth_rows, right))
        # The shorter column's last box takes the spare rows so the borders line up, unless that box is Sign-in:
        # Sign-in never grows empty rows, and blank space sits below it instead.
        tall = [sum(len(body) + 2 for _t, _n, body, _w in column) for column in columns]
        short = 0 if tall[0] < tall[1] else 1
        if columns[short][-1][0] != "Sign-in":
            columns[short][-1][2].extend([""] * abs(tall[0] - tall[1]))
        left_lines, right_lines = (
            [line for title, note, body, cell in column for line in box(title, note, body, cell, colour)]
            for column in columns
        )
        left_lines += [" " * left] * (len(right_lines) - len(left_lines))
        right_lines += [" " * right] * (len(left_lines) - len(right_lines))
        parts += [a + b for a, b in zip(left_lines, right_lines, strict=True)]
    else:
        if view is not None:
            parts += render_usage(view, now, usage_interval, colour, width, layout, others)
        if logins is not None:
            parts += box("Sign-in", "", render_auth(logins, now, colour, auth_inner), width, colour)
    max_lines = None
    if height is not None:
        # Fit the pane: the title, usage and sign-in boxes stay whole and only the cache box shrinks.
        # LiveTerminal.draw writes no newline after the last line, so the whole height is usable.
        max_lines = max(height - sum(part.count("\n") + 1 for part in parts), 0)
    hints: tuple[str, ...] = ()
    if ui is not None:
        hints = (KEY_HINT.format(cold="show" if ui.hide_cold else "hide"),) + ((HELP_LINE,) if ui.show_help else ())
    parts.append(
        render_tree(
            roots,
            now,
            colour,
            width,
            error,
            max_lines,
            cal=cal,
            layout=layout,
            hide_cold=ui.hide_cold if ui else False,
            selected=ui.selected if ui else None,
            hints=hints,
        )
    )
    lines = "\n".join(parts).split("\n")
    return "\n".join(lines[:height] if height is not None else lines)


# --- tmux status line ---------------------------------------------------------
def _tmux_text(text: str, colour: str | None = None) -> str:
    """Text for a tmux status line: `#` doubled (tmux reads `#` as a format), optionally in a palette colour."""
    text = text.replace("#", "##")
    if colour is None or colour not in _TMUX_HEX:
        return text
    return f"#[fg=#{_TMUX_HEX[colour]}]{text}#[default]"


def _ansi_text(text: str, colour: str | None = None) -> str:
    """Text for Claude Code's status line, which takes ANSI colour (no `#` doubling: that is tmux only)."""
    return _paint(text, colour)


def tmux_line(roots: list[TreeNode], view: plan_usage.UsageView | None, now: datetime, *, ansi: bool = False) -> str:
    """One line for a tmux status bar: the soonest warm cache and the Session and Week percent used.

    With `ansi` the same line is made for a Claude Code statusLine command: ANSI colours, no tmux codes.

    Built only from transcripts and the cached usage numbers, so it is fast and never prompts. A usage
    window whose reset time has passed is left out: its percent is from the last window.
    """
    fmt = _ansi_text if ansi else _tmux_text
    warm = [
        row.state
        for root in roots
        for row in (root.row, *(child.row for child in root.children))
        if row.state is not None and row.state.warm
    ]
    if warm:
        soonest = min(warm, key=lambda state: state.remaining_seconds)
        cache = fmt(format_duration(soonest.remaining_seconds, exact=True), _colour_for(soonest))
        pieces = [f"{fmt('cache')} {cache}"]
    else:
        pieces = [f"{fmt('cache')} {fmt('cold', GREY)}"]
    for window in view.windows if view is not None else ():
        letter = {"Session": "S", "Week": "W"}.get(window.label)
        if letter is None or window.used is None or (window.resets_at is not None and window.resets_at <= now):
            continue
        pieces.append(f"{fmt(letter)} {fmt(f'{window.used:.0f}%', _usage_colour(window.used))}")
    return " · ".join(pieces)


def default_projects() -> list[Path]:
    """The `projects` folder of every discovered Claude home (~/.claude and each ~/.claude-*), for the session scan."""
    return [home / "projects" for home in claude_auth.discover_homes()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="claude-watch", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--file", type=Path, help="one transcript to read instead of scanning all sessions")
    parser.add_argument(
        "--projects",
        type=Path,
        action="append",
        help="a Claude projects folder; repeat for more than one (default: ~/.claude and every ~/.claude-* home)",
    )
    parser.add_argument("--t3-db", type=Path, default=DEFAULT_T3_DB, help="T3 Code state database (read-only)")
    parser.add_argument(
        "--hours", type=float, default=2.0, help="include sessions modified in the last N hours (default 2)"
    )
    parser.add_argument(
        "--watch",
        type=int,
        metavar="SECONDS",
        help="live view; rescan for new sessions every N seconds (at least 5); changed transcripts show at once",
    )
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")
    parser.add_argument(
        "--tmux",
        action="store_true",
        help="print one line for a tmux status bar (soonest warm cache, Session and Week %%) and exit; "
        "reads only transcripts and the cached usage file",
    )
    parser.add_argument(
        "--statusline",
        action="store_true",
        help="use as Claude Code's statusLine command: read its JSON from stdin, save the plan limits it carries "
        "beside the usage cache (so the Plan usage box needs no request), and print one status line",
    )
    parser.add_argument(
        "--color",
        choices=["auto", "always", "never"],
        default="auto",
        help="colour the output (auto: only on a terminal, and not when NO_COLOR is set)",
    )
    parser.add_argument("--no-usage", action="store_true", help="skip the plan usage header")
    parser.add_argument("--no-auth", action="store_true", help="skip the sign-in block")
    parser.add_argument("--usage-only", action="store_true", help="print just the plan usage block")
    parser.add_argument(
        "--usage-interval",
        type=int,
        default=None,
        metavar="SECONDS",
        help="seconds between real usage requests (default: the saved value, else 600; lower values are raised "
        "to 300; HTTP 429s back off from 10 minutes, doubling up to 4 hours)",
    )
    parser.add_argument(
        "--usage-cache", type=Path, default=plan_usage.DEFAULT_CACHE, help="where usage numbers are cached"
    )
    parser.add_argument("--no-alerts", action="store_true", help="--watch: no desktop notifications")
    parser.add_argument(
        "--no-mouse",
        action="store_true",
        help="--watch: do not take mouse clicks (the terminal keeps plain drag-to-select)",
    )
    parser.add_argument(
        "--alert-minutes",
        type=float,
        default=5.0,
        metavar="MINUTES",
        help="--watch: notify when a warm cache has this many minutes left (default 5)",
    )
    parser.add_argument(
        "--alert-percent",
        type=float,
        default=1.0,
        metavar="PERCENT",
        help="--watch: only for caches that cost at least this %% of the session to re-warm (default 1.0)",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="show made-up sessions, usage and sign-ins; reads no files and makes no network or subprocess calls",
    )
    args = parser.parse_args(argv)
    # The usage endpoint rate limits hard, so polling faster than the default is never allowed (get_usage
    # clamps too); clamp here as well so the "next refresh" note and the sign-in re-read use the real value.
    saved = None if args.demo else settings.usage_interval()  # --demo reads no files
    args.usage_interval = max(args.usage_interval or saved or plan_usage.DEFAULT_INTERVAL, plan_usage.MIN_INTERVAL)
    demo = None
    demo_start = datetime.now(UTC)
    if args.demo:
        from . import demo  # only now: the fake data is never loaded in a real run

        args.no_alerts = True  # no desktop notifications for made-up caches
        # The own account's box is titled with its home; the demo's is always ~/.claude, never this shell's.
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        homes: list[Path] = []
    else:
        homes = args.projects or default_projects()
    if args.statusline:
        return run_statusline(args)
    if args.tmux and demo is not None:
        print(tmux_line(demo.tree(demo_start), demo.usage_view(demo_start), demo_start), flush=True)
        return 0
    if args.tmux:
        return run_tmux(args, homes)
    colour = args.color == "always" or (args.color == "auto" and sys.stdout.isatty() and "NO_COLOR" not in os.environ)
    usage_on = not args.no_usage
    # Sign-in ends days or weeks away, so it is read once per usage interval, not every tick.
    auth_on = not args.no_auth and not args.usage_only and args.file is None
    logins: list[claude_auth.Login] = []
    auth_read_at: float | None = None
    # Cost of one percent of the session limit. Worked out from the transcripts, so it is refreshed
    # only when they are re-read (collect_tree), never per frame.
    cal: estimate.Calibration | None = None
    alerter = None if args.no_alerts else claude_alerts.Alerter(args.alert_minutes, args.alert_percent)

    # A home whose sign-in was started from a click: (home, give up at, last read), re-read alone until it is in.
    signing_in: tuple[Path, float, float] | None = None

    def collect_auth(force: bool = False) -> list[claude_auth.Login]:
        nonlocal logins, auth_read_at, signing_in
        if not auth_on:
            return []
        if demo is not None:
            return demo.logins(demo_start)
        if signing_in is not None and not force:
            home, until, last = signing_in
            moment = time.monotonic()
            if moment >= until:
                signing_in = None
            elif moment - last >= AUTH_FAST_SECONDS:
                fresh = claude_auth.read_login(home)
                logins = claude_auth.remember([fresh if login.home == home else login for login in logins])
                signing_in = None if fresh.logged_in else (home, until, moment)
        if force or auth_read_at is None or time.monotonic() - auth_read_at >= args.usage_interval:
            logins = claude_auth.remember(claude_auth.read_logins(claude_auth.config_homes(homes)))
            auth_read_at = time.monotonic()
        return logins

    def collect_usage(now: datetime) -> plan_usage.UsageView | None:
        if not usage_on:
            return None
        if demo is not None:
            return demo.usage_view(demo_start)
        return plan_usage.get_usage(now, args.usage_cache, args.usage_interval)

    usage_logins: list[claude_auth.Login] = []
    usage_logins_at: float | None = None

    def signed_in_homes() -> list[Path]:
        """Homes signed in now: the Sign-in box's reading, or with that box off, one read per usage interval."""
        nonlocal usage_logins, usage_logins_at
        if auth_on:
            source = collect_auth()
        else:
            if usage_logins_at is None or time.monotonic() - usage_logins_at >= args.usage_interval:
                usage_logins = claude_auth.read_logins(claude_auth.config_homes(homes))
                usage_logins_at = time.monotonic()
            source = usage_logins
        return [login.home for login in source if login.logged_in]

    others_read: tuple[float, list[plan_usage.AccountUsage]] | None = None  # (monotonic time, accounts)

    def collect_others(now: datetime) -> list[plan_usage.AccountUsage]:
        """Every other signed-in account's usage, each with its own cache, token and back-off (see get_usage).

        Re-read at most every OTHERS_POLL_SECONDS, not on every one-second redraw: the views carry their own
        fetch and retry times, so the notes keep counting down, and a due fetch waits at most that long.
        """
        nonlocal others_read
        if not usage_on:
            return []
        if demo is not None:
            return demo.other_accounts(demo_start)
        if others_read is None or time.monotonic() - others_read[0] >= OTHERS_POLL_SECONDS:
            found = plan_usage.other_accounts(signed_in_homes(), args.usage_cache, now, args.usage_interval)
            others_read = (time.monotonic(), found)
        return others_read[1]

    found: Found | None = None  # the last full scan's candidates, reused by light refreshes

    def collect_tree(
        now: datetime, view: plan_usage.UsageView | None, *, full: bool = True
    ) -> tuple[list[TreeNode], str | None]:
        """Read transcripts and calibrate once. Returns the rows and an error message to show instead, if any.

        full=False is a light refresh: the homes are not scanned again and the calibration is kept, only the
        transcripts already known are stat-ed and read (see plan_refresh).
        """
        nonlocal cal, found
        if demo is not None:
            cal = demo.calibration()
            return demo.tree(demo_start), None
        if args.file is not None:
            if not args.file.is_file():
                return [], f"No transcript at {args.file}"
            row = load_row(args.file, now)
            roots = [TreeNode(row)] if row is not None else []
        else:
            found = discover(homes, args.hours * 3600, now.timestamp()) if full or found is None else found.restat()
            roots = build_tree(homes, now, args.hours * 3600, now.timestamp(), args.t3_db, found=found)
        if full:
            cal = calibrate_session(view, homes, now) if roots else None
        return roots, None

    def render(
        view: plan_usage.UsageView | None,
        roots: list[TreeNode],
        now: datetime,
        error=None,
        *,
        width: int | None = None,
        height: int | None = None,
        ui: ViewState | None = None,
        flash: Flash | None = None,
    ) -> str:
        width = width if width is not None else terminal_width()  # every render, so a resize shows in --watch
        if args.usage_only:
            if view is None:
                return "Usage is turned off (--no-usage)."
            return "\n".join(render_usage(view, now, args.usage_interval, colour, width, others=collect_others(now)))
        if args.json:
            payload = {"usage": usage_to_dict(view) if view else None}
            payload["accounts"] = accounts_to_dict(collect_others(now)) if view else []
            payload["auth"] = auth_to_dict(collect_auth()) if auth_on else None
            payload["calibration"] = calibration_to_dict(cal)
            payload["sessions"] = [node_to_dict(n, cal) for n in roots]
            return json.dumps(payload, indent=2)
        return compose_frame(
            now=now,
            width=width,
            colour=colour,
            roots=roots,
            view=view,
            others=collect_others(now),
            usage_interval=args.usage_interval,
            logins=collect_auth() if auth_on else None,
            error=error,
            cal=cal,
            height=height,
            ui=ui,
            flash=flash,
        )

    if args.watch is None:
        now = datetime.now(UTC)
        view = collect_usage(now)
        roots, error = ([], None) if args.usage_only else collect_tree(now, view)
        if error:
            print(error, file=sys.stderr)
            return 1
        print(render(view, roots, now), flush=True)
        return 0

    refresh_every = max(args.watch, 5)
    if not sys.stdout.isatty():
        # Piped output: plain frames, one per refresh, no cursor tricks.
        try:
            while True:
                now = datetime.now(UTC)
                view = collect_usage(now)
                roots, error = ([], None) if args.usage_only else collect_tree(now, view)
                print(render(view, roots, now, error), flush=True)
                print(flush=True)
                if alerter is not None:
                    alerter.check(alert_rows(roots, cal), now)
                time.sleep(refresh_every)
        except KeyboardInterrupt:
            return 0

    # Terminal: redraw the whole frame every second, and at once on a key or a resize, so the countdowns tick.
    # Transcripts on screen are stat-ed every second and re-read as soon as one changes (only the new lines are
    # parsed, see _read_records), without scanning the homes again. A full rescan, which also finds new sessions
    # and recalibrates, runs every refresh_every seconds, when usage is fetched again (at most every
    # MIN_FULL_RESCAN_SECONDS), or on `r`: see plan_refresh.
    roots: list[TreeNode] = []
    error: str | None = None
    last_full: float | None = None  # monotonic time of the last full rescan
    fetched = None
    seen: dict[Path, tuple[int, int] | None] = {}
    ui = ViewState(selected=demo.SELECTED if demo is not None else None)
    flash: tuple[Flash, float] | None = None  # the message and the monotonic time it expires
    asked_at_interval: int | None = None  # the interval the back-off prompt was last shown for: once per interval
    try:
        with term.LiveTerminal(mouse=not args.no_mouse) as lt:
            while True:
                now = datetime.now(UTC)
                view = collect_usage(now)
                new_fetch = view is not None and view.fetched_at != fetched
                plan = (
                    plan_refresh(
                        last_full=last_full,
                        now=time.monotonic(),
                        every=refresh_every,
                        new_fetch=new_fetch,
                        reload=ui.reload,
                        changed=bool(seen) and files_changed(seen),
                    )
                    if not args.usage_only
                    else None
                )
                if plan is not None:
                    if ui.reload:
                        collect_auth(force=True)
                    roots, error = collect_tree(now, view, full=plan == "full")
                    seen = watch_snapshot(roots)
                    if plan == "full":
                        last_full = time.monotonic()
                # A fetch seen while a full rescan is held back stays pending, so the calibration follows it.
                if view is not None and (plan == "full" or not new_fetch or args.usage_only):
                    fetched = view.fetched_at
                shown = _retick_roots(roots, now) if roots else roots
                if alerter is not None:
                    for alert in alerter.check(alert_rows(shown, cal), now):
                        flash = (Flash(f"{alert.title}: {alert.message}", ORANGE), time.monotonic() + ALERT_SECONDS)
                ui = resolve_selection(ui, selectable_ids(shown, ui.hide_cold))
                if ui.copy:
                    row = find_row(shown, ui.selected)
                    command = resume_command(row) if row is not None else None
                    ok = command is not None and term.copy_to_clipboard(command)
                    text, tint = ("copied resume command", GREEN) if ok else ("copy failed", ORANGE)
                    flash = (Flash(text, tint), time.monotonic() + COPY_SECONDS)
                ui = replace(ui, reload=False, copy=False)
                if flash is not None and time.monotonic() >= flash[1]:
                    flash = None
                if ui.prompt is None and asked_at_interval != args.usage_interval:
                    question = long_backoff_question(view, collect_others(now), args.usage_interval)
                    if question is not None:
                        ui = replace(ui, prompt=question)
                        asked_at_interval = args.usage_interval
                shown_flash = (
                    Flash(ui.prompt.line(), ORANGE) if ui.prompt is not None else (flash[0] if flash else None)
                )
                columns, lines = lt.size()
                frame = render(
                    view,
                    shown,
                    now,
                    error,
                    width=max(MIN_WIDTH, columns),
                    height=lines,
                    ui=ui,
                    flash=shown_flash,
                )
                if not args.usage_only:
                    lt.set_title(window_title(shown))
                lt.draw(frame)
                ui = handle_key(ui, lt.wait(1.0))  # a key or a resize returns at once, so it redraws at once
                if ui.quit:
                    return 0
                if ui.answer is not None:
                    seconds = max(min(ui.answer, PROMPT_DELAY_LIMIT) * 60, plan_usage.MIN_INTERVAL)
                    args.usage_interval = asked_at_interval = seconds
                    where = settings.save({"usage_interval": seconds})
                    every = format_duration(seconds)
                    text = f"usage asked every {every} from now on (saved in {claude_auth.tilde(where)})"
                    flash = (Flash(text, GREEN), time.monotonic() + COPY_SECONDS)
                if ui.click is not None and auth_on:
                    target = login_at(frame, *ui.click, collect_auth())
                    if target is not None:
                        flash = (start_login(target, collect_auth()), time.monotonic() + COPY_SECONDS)
                        signing_in = (target.home, time.monotonic() + AUTH_FAST_WINDOW, time.monotonic())
                if ui.update:
                    # Say so first: a Homebrew upgrade can take a while, and the loop waits for it.
                    checking = Flash("checking for an update…", GREY)
                    lt.draw(
                        render(
                            view, shown, now, error, width=max(MIN_WIDTH, columns), height=lines, ui=ui, flash=checking
                        )
                    )
                    outcome = update.check_and_update(__version__)
                    if outcome.restart:
                        raise update.restart_command(update.detect())
                    flash = (Flash(outcome.message, GREEN if outcome.ok else ORANGE), time.monotonic() + ALERT_SECONDS)
                ui = replace(ui, answer=None, declined=False, click=None, update=False)
    except KeyboardInterrupt:
        return 0
    except update.Restart as restart:  # raised inside the live view, so the terminal is already restored
        restart.exec()
        return 0  # not reached: exec replaces this process


def run_tmux(args: argparse.Namespace, homes: list[Path]) -> int:
    """--tmux: print one status-bar line and return. No network, sign-in check, calibration or Keychain."""
    now = datetime.now(UTC)
    try:
        roots = build_tree(homes, now, args.hours * 3600, now.timestamp(), args.t3_db)
        view = plan_usage.read_cached(args.usage_cache)
    except Exception:  # noqa: BLE001 - a status bar must print a line, not a traceback, whatever went wrong
        roots, view = [], None
    print(tmux_line(roots, view, now), flush=True)
    return 0


STATUSLINE_STDIN_LIMIT = 4_000_000  # bytes; a status-line payload is a few KB, so more is not ours


def run_statusline(args: argparse.Namespace, stdin=None) -> int:
    """--statusline: save the plan limits from Claude Code's JSON on stdin, print one line. Always exits 0.

    Claude Code runs this on every status-line render and shows whatever it prints, so it must be quick and
    must never fail loudly: bad or missing input, an unwritable cache or a transcript that will not parse
    all just print less. No network, no Keychain, no sign-in check.
    """
    now = datetime.now(UTC)
    payload: object = None
    try:
        raw = (stdin or sys.stdin).read(STATUSLINE_STDIN_LIMIT)
        payload = json.loads(raw)
    except OSError, ValueError:
        payload = None
    with contextlib.suppress(OSError):
        # Claude Code runs this with its own environment, so CLAUDE_CONFIG_DIR names the account that reported.
        account = plan_usage.current_account()
        plan_usage.save_statusline(payload, now, plan_usage.statusline_path(args.usage_cache, account), account)
    # Only this session's own transcript, named in the payload: cheap, unlike scanning every home.
    roots: list[TreeNode] = []
    transcript = payload.get("transcript_path") if isinstance(payload, dict) else None
    try:
        if isinstance(transcript, str) and Path(transcript).is_file():
            row = load_row(Path(transcript), now)
            roots = [TreeNode(row)] if row is not None else []
        view = plan_usage.read_cached(args.usage_cache, now)
        print(tmux_line(roots, view, now, ansi=True), flush=True)
    except Exception:  # noqa: BLE001 - a status line must stay quiet, whatever went wrong
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
