"""Read an append-only JSON Lines file incrementally. Stdlib only, read-only.

Transcripts only ever grow, and a live session appends a line every few seconds, so re-parsing a
whole file (tens of MB) on every refresh is wasted work. `advance` hands back just the complete
lines written since the last call, and says when the file was replaced or cut short, so the caller
must start over.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

HEAD_BYTES = 256  # the file's first bytes, compared on growth to notice a different file under the same name


@dataclass(frozen=True)
class Marker:
    """Where the last read stopped, and enough of the file's identity to know it is still the same file."""

    ino: int
    size: int  # size when it was read
    mtime_ns: int
    offset: int  # bytes consumed: everything up to and including the last newline
    head: bytes
    tail: bytes = b""  # bytes after the last newline: a line still being written (or one with no final newline)


def advance(path: Path, prev: Marker | None) -> tuple[Marker, list[bytes], bool]:
    """(new marker, complete lines since `prev`, restarted). Raises OSError when the file cannot be read.

    `restarted` is True when the lines are the whole file, because there was no `prev` or the file was
    replaced (new inode or different first bytes), shrank, or was rewritten in place (same size, new
    mtime). The caller then discards what it kept from `prev`. An unchanged file returns no lines and
    `prev` itself. The unterminated end of the file is not returned as a line; it is `marker.tail`.
    """
    stat = os.stat(path)
    if prev is not None and (stat.st_ino, stat.st_size, stat.st_mtime_ns) == (prev.ino, prev.size, prev.mtime_ns):
        return prev, [], False
    with path.open("rb") as handle:
        head = handle.read(min(HEAD_BYTES, stat.st_size))
        restart = (
            prev is None
            or stat.st_ino != prev.ino
            or stat.st_size < prev.size
            or (stat.st_size == prev.size)  # same size but a new mtime: rewritten in place
            or not head.startswith(prev.head[: len(head)])
            or len(head) < len(prev.head)
        )
        start = 0 if restart or prev is None else prev.offset
        handle.seek(start)
        data = handle.read(max(stat.st_size - start, 0))  # only what the stat saw, so size and bytes agree
    cut = data.rfind(b"\n") + 1
    marker = Marker(stat.st_ino, stat.st_size, stat.st_mtime_ns, start + cut, head, data[cut:])
    return marker, data[:cut].split(b"\n")[:-1], restart
