"""Terminal session for claude-watch --watch: alternate screen, raw-ish keys, clean restore on any exit.

Stdlib only. Use as a context manager; call wait() for keys/resizes and draw() for frames.
"""

from __future__ import annotations

import contextlib
import os
import select
import shutil
import signal
import subprocess
import sys
import termios
import threading
import time
import tty
from collections import deque
from typing import TextIO

_CSI_ARROWS = {"A": "up", "B": "down", "C": "right", "D": "left"}
# How long to wait after a lone ESC for the rest of an escape sequence. Terminals send the whole
# sequence in one write, so a few ms is plenty; longer would make a real Esc press feel laggy.
_ESC_GRACE = 0.05


# Clipboard tools in order of preference: macOS, Wayland, then the two X11 ones.
_CLIPBOARD_COMMANDS = (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-b"])


def copy_to_clipboard(text: str) -> bool:
    """Copy text with the first clipboard tool installed. False if none is, or it fails or hangs."""
    for command in _CLIPBOARD_COMMANDS:
        if shutil.which(command[0]) is None:
            continue
        try:
            result = subprocess.run(command, input=text.encode(), timeout=5, check=False)
        except OSError, subprocess.SubprocessError:
            return False
        return result.returncode == 0
    return False


class LiveTerminal:
    """Full-screen live view. Enter hides the cursor and switches to the alternate screen; exit undoes all of it."""

    def __init__(self, out: TextIO | None = None, in_fd: int | None = None, mouse: bool = False) -> None:
        self.out = out if out is not None else sys.stdout
        # Mouse clicks come back from wait() as "click:<column>:<row>" (1-based). Only presses and releases are
        # reported (mode 1000, SGR encoding 1006): no motion, so moving the pointer never wakes the loop.
        self.mouse = mouse
        self.in_fd = in_fd if in_fd is not None else sys.stdin.fileno()
        self.resized = False
        self._saved_attrs: list | None = None
        self._old_handlers: dict[int, object] = {}
        self._pending: deque[str] = deque()
        self._buf = b""
        self._eof = False
        self._wake_r = self._wake_w = -1
        self._last_lines: list[str] | None = None  # the frame on screen; None means it must be painted in full
        self._last_title: str | None = None

    # -- lifecycle -------------------------------------------------------------------------

    def __enter__(self) -> LiveTerminal:
        # Everything after the first write is inside try so a failure half-way still restores.
        try:
            self._wake_r, self._wake_w = os.pipe()
            os.set_blocking(self._wake_r, False)
            os.set_blocking(self._wake_w, False)
            # CSI 22;0t saves the title; ?1049h saves the cursor and switches screens (no DECSC needed).
            self._write("\033[22;0t\033[?1049h\033[?25l" + ("\033[?1000h\033[?1006h" if self.mouse else ""))
            if os.isatty(self.in_fd):
                self._saved_attrs = termios.tcgetattr(self.in_fd)
                # cbreak: no echo, no line buffering, but ISIG stays so Ctrl-C still raises KeyboardInterrupt.
                tty.setcbreak(self.in_fd)
            self._install_handlers()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self._restore_handlers()
        try:
            if self._saved_attrs is not None:
                termios.tcsetattr(self.in_fd, termios.TCSADRAIN, self._saved_attrs)
                self._saved_attrs = None
        finally:
            try:
                self._write(("\033[?1006l\033[?1000l" if self.mouse else "") + "\033[?25h\033[?1049l\033[23;0t")
            finally:
                for fd in (self._wake_r, self._wake_w):
                    if fd >= 0:
                        os.close(fd)
                self._wake_r = self._wake_w = -1

    def _install_handlers(self) -> None:
        # Python signal handlers can only be installed (and only run) on the main thread. Elsewhere
        # we skip them: the caller then gets no SIGTERM cleanup or resize events, but nothing breaks.
        if threading.current_thread() is not threading.main_thread():
            return
        self._old_handlers[signal.SIGTERM] = signal.signal(signal.SIGTERM, self._on_terminate)
        self._old_handlers[signal.SIGHUP] = signal.signal(signal.SIGHUP, self._on_terminate)
        self._old_handlers[signal.SIGWINCH] = signal.signal(signal.SIGWINCH, self._on_winch)

    def _restore_handlers(self) -> None:
        for sig, old in self._old_handlers.items():
            signal.signal(sig, old)  # type: ignore[arg-type]
        self._old_handlers.clear()

    @staticmethod
    def _on_terminate(signum: int, frame: object) -> None:
        # Raising SystemExit unwinds through __exit__, so the terminal is restored.
        raise SystemExit(128 + signum)

    def _on_winch(self, signum: int, frame: object) -> None:
        self.resized = True
        # Pipe full means a wake-up is already pending, so a dropped write is harmless.
        with contextlib.suppress(BlockingIOError, OSError):
            os.write(self._wake_w, b"\0")  # wake select(); PEP 475 would otherwise just retry it

    def _write(self, s: str) -> None:
        self.out.write(s)
        self.out.flush()

    # -- input -----------------------------------------------------------------------------

    def wait(self, timeout: float) -> str | None:
        """Block up to timeout seconds. Returns a key name, 'resize', or None on timeout."""
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            if self.resized:
                self.resized = False
                self._drain_wake()
                self.invalidate()  # the terminal may have reflowed the old frame: repaint all of it
                return "resize"
            if self._pending:
                return self._pending.popleft()
            remaining = max(deadline - time.monotonic(), 0.0)
            fds = [self._wake_r] if self._eof else [self.in_fd, self._wake_r]
            ready, _, _ = select.select(fds, [], [], remaining)
            if self._wake_r in ready:
                self._drain_wake()
            if self.in_fd in ready:
                self._read_input()
            if not ready and not self._pending and not self.resized:
                return None
            if time.monotonic() >= deadline and not self._pending and not self.resized:
                return None

    def _drain_wake(self) -> None:
        try:
            while os.read(self._wake_r, 64):
                pass
        except BlockingIOError, OSError:
            pass

    def _read_input(self) -> None:
        data = os.read(self.in_fd, 256)
        if not data:
            self._eof = True  # stdin closed: stop polling it (it would be readable forever)
            return
        self._buf += data
        self._parse()

    def _parse(self) -> None:
        buf = self._buf.decode("utf-8", errors="ignore")
        self._buf = b""
        i = 0
        while i < len(buf):
            ch = buf[i]
            if ch != "\033":
                self._pending.append(ch)
                i += 1
                continue
            rest = buf[i + 1 :]
            if not rest:
                # Lone ESC: either the Esc key or the start of a sequence split across reads.
                ready, _, _ = select.select([self.in_fd], [], [], _ESC_GRACE)
                if ready:
                    more = os.read(self.in_fd, 256)
                    if more:
                        buf += more.decode("utf-8", errors="ignore")
                        continue
                self._pending.append("esc")
                break
            if rest.startswith("[<"):
                # SGR mouse report: ESC [ < button ; column ; row, then M (press) or m (release).
                j = 2
                while j < len(rest) and rest[j] in "0123456789;":
                    j += 1
                if j >= len(rest):
                    break  # truncated: drop it
                fields = rest[2:j].split(";")
                if rest[j] == "M" and len(fields) == 3 and all(f.isdigit() for f in fields):
                    button, column, row = (int(f) for f in fields)
                    if button & ~(4 | 8 | 16) == 0:  # the left button, any modifier; no wheel, no motion
                        self._pending.append(f"click:{column}:{row}")
                i += 1 + j + 1
                continue
            if rest[0] in "[O":
                # CSI/SS3 sequence: parameters, then one final byte. Only plain arrows are named.
                j = 1
                while j < len(rest) and rest[j] in "0123456789;":
                    j += 1
                if j < len(rest):
                    name = _CSI_ARROWS.get(rest[j]) if j == 1 else None
                    if name:
                        self._pending.append(name)
                    i += 1 + j + 1
                    continue
                break  # truncated sequence: drop it
            # ESC followed by something else (Alt-key): report the Esc, keep the character.
            self._pending.append("esc")
            i += 1

    # -- output ----------------------------------------------------------------------------

    def invalidate(self) -> None:
        """Forget what is on screen, so the next draw() repaints every line."""
        self._last_lines = None

    def draw(self, text: str) -> None:
        """Bring the screen to `text`, writing only what differs from the last frame.

        An identical frame writes nothing. Otherwise only the changed lines are rewritten, each in place
        (cursor move, erase the line, the line), so no full-screen clear is sent. The first frame, and the first
        one after invalidate(), clears the screen and repaints everything.

        Each line is erased before it is written, never after: a line that fills the width leaves the cursor
        on its last cell (pending wrap), and an erase-to-EOL sent then wipes that cell in xterm and Ghostty
        (and so Rex), dropping the right border. Every line is placed with a cursor move, so no newline is
        written and a full-height frame never scrolls.
        """
        lines = text.splitlines()
        previous = self._last_lines
        if previous == lines:
            return
        # ?2026 is synchronized output: the terminal paints the frame at once (ignored where unsupported).
        out = ["\033[?2026h"]
        if previous is None:
            out.append("\033[H\033[2J")
            out += [f"\033[{index + 1};1H{line}" for index, line in enumerate(lines)]
        else:
            for index, line in enumerate(lines):
                if index >= len(previous) or previous[index] != line:
                    out.append(f"\033[{index + 1};1H\033[2K{line}")
            if len(lines) < len(previous):
                out.append(f"\033[{len(lines) + 1};1H\033[J")  # the frame got shorter: clear the leftover lines
        out.append("\033[?2026l")
        self._write("".join(out))
        self._last_lines = lines

    def set_title(self, text: str) -> None:
        clean = "".join(c for c in text if c.isprintable())
        if clean == self._last_title:
            return
        self._write(f"\033]0;{clean}\033\\")
        self._last_title = clean

    def size(self) -> tuple[int, int]:
        """(columns, lines)."""
        s = shutil.get_terminal_size((100, 24))
        return s.columns, s.lines
