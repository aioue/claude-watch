"""LiveTerminal: escape sequences, restore on exit, signals and key decoding. Uses pipes and a pty."""

from __future__ import annotations

import io
import os
import pty
import signal
import subprocess
import termios
import threading
import time
import unittest
from unittest import mock

from claude_watch import term

ENTER = "\033[22;0t\033[?1049h\033[?25l"
LEAVE = "\033[?25h\033[?1049l\033[23;0t"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.r, self.w = os.pipe()
        self.out = io.StringIO()
        self.addCleanup(os.close, self.r)
        self.addCleanup(os.close, self.w)

    def lt(self) -> term.LiveTerminal:
        return term.LiveTerminal(self.out, self.r)


class DrawTitle(Base):
    def test_draw_sync_markers_and_no_trailing_newline(self) -> None:
        with self.lt() as t:
            self.out.truncate(0), self.out.seek(0)
            t.draw("one\ntwo\n")
        frame = self.out.getvalue().split(LEAVE)[0]
        self.assertEqual(frame, "\033[?2026h\033[H\033[2J\033[1;1Hone\033[2;1Htwo\033[?2026l")

    def written(self, t: term.LiveTerminal, text: str) -> str:
        """What draw() wrote for `text`."""
        self.out.truncate(0), self.out.seek(0)
        t.draw(text)
        return self.out.getvalue()

    def test_identical_frame_writes_nothing(self) -> None:
        with self.lt() as t:
            t.draw("one\ntwo")
            self.assertEqual(self.written(t, "one\ntwo"), "")
            self.assertEqual(self.written(t, "one\ntwo\n"), "")  # same lines, trailing newline

    def test_changed_line_rewrites_only_that_line(self) -> None:
        with self.lt() as t:
            t.draw("one\ntwo\nthree")
            self.assertEqual(self.written(t, "one\n2\nthree"), "\033[?2026h\033[2;1H\033[2K2\033[?2026l")

    def test_partial_frame_has_no_full_clear(self) -> None:
        with self.lt() as t:
            t.draw("a\nb\nc")
            frame = self.written(t, "a\nB\nc")
        for forbidden in ("\033[2J", "\033[H", "\033[J", "\033c"):
            self.assertNotIn(forbidden, frame)

    def test_no_erase_after_a_line(self) -> None:
        # A full-width line leaves the cursor on its last cell; an erase sent then wipes that cell in
        # xterm and Ghostty. So every erase comes before its line, in a full paint and in a partial one.
        with self.lt() as t:
            for text in ("one\ntwo", "one\n2", "a\nb\nc"):
                frame = self.written(t, text)
                self.assertNotRegex(frame, r"(?<!H)\x1b\[[0-2]?[KJ]")  # every erase straight after a cursor move
                self.assertNotIn("\n", frame)

    def test_shorter_frame_clears_the_leftover_lines(self) -> None:
        with self.lt() as t:
            t.draw("a\nb\nc")
            self.assertEqual(self.written(t, "a\nb"), "\033[?2026h\033[3;1H\033[J\033[?2026l")

    def test_longer_frame_writes_the_new_lines(self) -> None:
        with self.lt() as t:
            t.draw("a\nb")
            self.assertEqual(self.written(t, "a\nb\nc"), "\033[?2026h\033[3;1H\033[2Kc\033[?2026l")

    def test_invalidate_repaints_everything(self) -> None:
        with self.lt() as t:
            t.draw("one\ntwo")
            t.invalidate()
            self.assertEqual(self.written(t, "one\ntwo"), "\033[?2026h\033[H\033[2J\033[1;1Hone\033[2;1Htwo\033[?2026l")

    def test_resize_repaints_everything_even_when_the_frame_is_unchanged(self) -> None:
        with self.lt() as t:
            t.draw("one\ntwo")
            t.resized = True
            self.assertEqual(t.wait(1), "resize")
            self.assertEqual(self.written(t, "one\ntwo"), "\033[?2026h\033[H\033[2J\033[1;1Hone\033[2;1Htwo\033[?2026l")
            self.assertEqual(self.written(t, "one\ntwo"), "")

    def test_key_press_with_unchanged_frame_writes_nothing(self) -> None:
        with self.lt() as t:
            t.draw("one")
            os.write(self.w, b"x")
            self.assertEqual(t.wait(1), "x")
            self.assertEqual(self.written(t, "one"), "")

    def test_set_title_only_when_it_changes(self) -> None:
        with self.lt() as t:
            self.out.truncate(0), self.out.seek(0)
            t.set_title("a")
            t.set_title("a")
            self.assertEqual(self.out.getvalue(), "\033]0;a\033\\")
            t.set_title("b")
            self.assertTrue(self.out.getvalue().endswith("\033]0;b\033\\"))

    def test_draw_empty(self) -> None:
        with self.lt() as t:
            self.out.truncate(0), self.out.seek(0)
            t.draw("")
        self.assertTrue(self.out.getvalue().startswith("\033[?2026h\033[H\033[2J\033[?2026l"))

    def test_set_title_strips_control_chars(self) -> None:
        with self.lt() as t:
            self.out.truncate(0), self.out.seek(0)
            t.set_title("a\033]b\x07c\nd")
        self.assertIn("\033]0;a]bcd\033\\", self.out.getvalue())

    def test_size(self) -> None:
        cols, lines = self.lt().size()
        self.assertGreater(cols, 0)
        self.assertGreater(lines, 0)


class Cleanup(Base):
    @staticmethod
    def _flags(attrs: int | list) -> list:
        # The macOS pty sets a kernel-owned bit (0x20000000) in lflag after any tcsetattr; mask it out.
        if isinstance(attrs, int):
            attrs = termios.tcgetattr(attrs)
        return [attrs[0], attrs[1], attrs[2], attrs[3] & ~0x20000000, attrs[4], attrs[5]]

    def test_normal_exit(self) -> None:
        with self.lt():
            self.assertEqual(self.out.getvalue(), ENTER)
        self.assertEqual(self.out.getvalue(), ENTER + LEAVE)

    def test_exception_exit(self) -> None:
        with self.assertRaises(ValueError), self.lt():
            raise ValueError("boom")
        self.assertTrue(self.out.getvalue().endswith(LEAVE))

    def test_sigterm_raises_systemexit_and_restores(self) -> None:
        before = signal.getsignal(signal.SIGTERM)
        with self.assertRaises(SystemExit) as cm, self.lt() as t:
            os.kill(os.getpid(), signal.SIGTERM)
            t.wait(2)
        self.assertEqual(cm.exception.code, 128 + signal.SIGTERM)
        self.assertTrue(self.out.getvalue().endswith(LEAVE))
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_sighup_and_handlers_restored(self) -> None:
        before = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGWINCH)}
        with self.assertRaises(SystemExit), self.lt() as t:
            os.kill(os.getpid(), signal.SIGHUP)
            t.wait(2)
        self.assertEqual({s: signal.getsignal(s) for s in before}, before)

    def test_termios_cbreak_and_restore(self) -> None:
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        orig = termios.tcgetattr(slave)
        with term.LiveTerminal(self.out, slave):
            lflag = termios.tcgetattr(slave)[3]
            self.assertFalse(lflag & termios.ECHO)
            self.assertFalse(lflag & termios.ICANON)
            self.assertTrue(lflag & termios.ISIG)
        self.assertEqual(self._flags(slave), self._flags(orig))

    def test_termios_restored_on_exception(self) -> None:
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        orig = termios.tcgetattr(slave)
        with self.assertRaises(RuntimeError), term.LiveTerminal(self.out, slave):
            raise RuntimeError
        self.assertEqual(self._flags(slave), self._flags(orig))


class Wait(Base):
    def test_timeout_returns_none(self) -> None:
        with self.lt() as t:
            start = time.monotonic()
            self.assertIsNone(t.wait(0.2))
            self.assertAlmostEqual(time.monotonic() - start, 0.2, delta=0.15)

    def test_key(self) -> None:
        with self.lt() as t:
            os.write(self.w, b"q")
            self.assertEqual(t.wait(1), "q")

    def test_several_keys_queue(self) -> None:
        with self.lt() as t:
            os.write(self.w, b"jk")
            self.assertEqual([t.wait(1), t.wait(1)], ["j", "k"])

    def test_arrows(self) -> None:
        with self.lt() as t:
            os.write(self.w, b"\033[A\033[B\033OA\033[C\033[D")
            self.assertEqual([t.wait(1) for _ in range(5)], ["up", "down", "up", "right", "left"])

    def test_lone_esc(self) -> None:
        with self.lt() as t:
            os.write(self.w, b"\033")
            self.assertEqual(t.wait(1), "esc")

    def test_unknown_sequence_ignored(self) -> None:
        with self.lt() as t:
            os.write(self.w, b"\033[5~x")
            self.assertEqual(t.wait(1), "x")

    def test_key_arriving_during_wait(self) -> None:
        with self.lt() as t:
            threading.Timer(0.1, os.write, (self.w, b"r")).start()
            start = time.monotonic()
            self.assertEqual(t.wait(2), "r")
            self.assertLess(time.monotonic() - start, 1)

    def test_resize_wakes_wait(self) -> None:
        with self.lt() as t:
            threading.Timer(0.1, os.kill, (os.getpid(), signal.SIGWINCH)).start()
            start = time.monotonic()
            self.assertEqual(t.wait(5), "resize")
            self.assertLess(time.monotonic() - start, 2)
            self.assertIsNone(t.wait(0.05))  # flag was consumed

    def test_eof_does_not_busy_loop(self) -> None:
        os.close(self.w)
        self.w = os.open(os.devnull, os.O_RDONLY)  # keep the cleanup close valid
        with self.lt() as t:
            start = time.monotonic()
            self.assertIsNone(t.wait(0.3))
            self.assertGreaterEqual(time.monotonic() - start, 0.25)


class Clipboard(unittest.TestCase):
    def run_with(self, installed: set[str], returncode: int = 0):
        def which(name: str) -> str | None:
            return f"/bin/{name}" if name in installed else None

        done = subprocess.CompletedProcess([], returncode)
        with (
            mock.patch.object(term.shutil, "which", side_effect=which),
            mock.patch.object(term.subprocess, "run", return_value=done) as run,
        ):
            ok = term.copy_to_clipboard("hello")
        return ok, run

    def test_prefers_pbcopy_then_wayland_then_x11(self) -> None:
        ok, run = self.run_with({"pbcopy", "wl-copy", "xclip", "xsel"})
        self.assertTrue(ok)
        self.assertEqual(run.call_args.args[0], ["pbcopy"])
        self.assertEqual(run.call_args.kwargs["input"], b"hello")
        self.assertEqual(self.run_with({"wl-copy", "xclip"})[1].call_args.args[0], ["wl-copy"])
        self.assertEqual(self.run_with({"xclip", "xsel"})[1].call_args.args[0], ["xclip", "-selection", "clipboard"])
        self.assertEqual(self.run_with({"xsel"})[1].call_args.args[0], ["xsel", "-b"])

    def test_false_when_no_tool_or_the_tool_fails(self) -> None:
        ok, run = self.run_with(set())
        self.assertFalse(ok)
        run.assert_not_called()
        self.assertFalse(self.run_with({"pbcopy"}, returncode=1)[0])


if __name__ == "__main__":
    unittest.main()
