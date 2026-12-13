"""Incremental transcript reads: only appended lines are parsed, and a replaced or cut file starts over."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from claude_watch import cli as cw
from claude_watch import tail

T0 = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)
NOW = T0 + timedelta(minutes=5)


def stamp(seconds: int) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def user(seconds: int, text: str = "hello", **extra) -> str:
    return json.dumps(
        {
            "type": "user",
            "timestamp": stamp(seconds),
            "cwd": "/work",
            "message": {"role": "user", "content": text},
            **extra,
        }
    )


def assistant(seconds: int, model: str = "claude-opus-5-5", ttl: str = "ephemeral_1h_input_tokens") -> str:
    usage = {
        "input_tokens": 1,
        "cache_read_input_tokens": 1000,
        "cache_creation_input_tokens": 500,
        "cache_creation": {ttl: 500},
    }
    return json.dumps(
        {
            "type": "assistant",
            "timestamp": stamp(seconds),
            "message": {"id": f"m{seconds}", "model": model, "usage": usage},
        }
    )


class TempCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "proj" / "sess.jsonl"
        self.path.parent.mkdir()
        cw._SCANS.clear()

    def write(self, *lines: str) -> None:
        self.path.write_text("".join(line + "\n" for line in lines))

    def append(self, text: str) -> None:
        with self.path.open("a") as handle:
            handle.write(text)


class TailTests(TempCase):
    def test_first_read_returns_every_complete_line(self):
        self.write("a", "b")
        marker, lines, restarted = tail.advance(self.path, None)
        self.assertEqual((lines, restarted, marker.tail), ([b"a", b"b"], True, b""))

    def test_unchanged_file_returns_the_same_marker_and_no_lines(self):
        self.write("a")
        marker, _, _ = tail.advance(self.path, None)
        again, lines, restarted = tail.advance(self.path, marker)
        self.assertIs(again, marker)
        self.assertEqual((lines, restarted), ([], False))

    def test_growth_returns_only_the_new_lines(self):
        self.write("a")
        marker, _, _ = tail.advance(self.path, None)
        self.append("b\nc\n")
        marker, lines, restarted = tail.advance(self.path, marker)
        self.assertEqual((lines, restarted), ([b"b", b"c"], False))

    def test_partial_last_line_waits_for_its_newline(self):
        self.write("a")
        marker, _, _ = tail.advance(self.path, None)
        self.append("bb")
        marker, lines, _ = tail.advance(self.path, marker)
        self.assertEqual((lines, marker.tail), ([], b"bb"))
        self.append("b\n")
        marker, lines, restarted = tail.advance(self.path, marker)
        self.assertEqual((lines, restarted, marker.tail), ([b"bbb"], False, b""))

    def test_truncation_restarts(self):
        self.write("aaaa", "bbbb")
        marker, _, _ = tail.advance(self.path, None)
        self.write("c")
        _, lines, restarted = tail.advance(self.path, marker)
        self.assertEqual((lines, restarted), ([b"c"], True))

    def test_replacement_by_a_larger_file_restarts(self):
        self.write("aaaa")
        marker, _, _ = tail.advance(self.path, None)
        other = self.dir / "other.jsonl"
        other.write_text("zzzz\nyyyy\nxxxx\n")
        os.replace(other, self.path)  # new inode, bigger
        _, lines, restarted = tail.advance(self.path, marker)
        self.assertEqual((lines, restarted), ([b"zzzz", b"yyyy", b"xxxx"], True))

    def test_rewritten_in_place_with_the_same_size_restarts(self):
        self.write("aaaa")
        marker, _, _ = tail.advance(self.path, None)
        self.path.write_text("bbbb\n")
        os.utime(self.path, ns=(marker.mtime_ns + 5_000_000_000,) * 2)
        _, lines, restarted = tail.advance(self.path, marker)
        self.assertEqual((lines, restarted), ([b"bbbb"], True))

    def test_different_first_bytes_after_growth_restarts(self):
        self.write("aaaa")
        marker, _, _ = tail.advance(self.path, None)
        self.path.write_text("zzzz\nyyyy\nxxxx\n")  # same inode, larger, but not the same file
        _, lines, restarted = tail.advance(self.path, marker)
        self.assertTrue(restarted)
        self.assertEqual(len(lines), 3)

    def test_missing_file_raises(self):
        with self.assertRaises(OSError):
            tail.advance(self.dir / "nope.jsonl", None)


class LoadRowTests(TempCase):
    def full_read(self, now=NOW):
        """What a from-scratch parse says, for comparison with the incremental one."""
        cw._SCANS.clear()
        return cw.load_row(self.path, now)

    def test_incremental_equals_full_parse_after_each_append(self):
        steps = [
            [user(0, "first prompt\nsecond line"), assistant(5)],
            [
                json.dumps({"type": "custom-title", "customTitle": "Named"}),
                user(60),
                assistant(65, ttl="ephemeral_5m_input_tokens"),
            ],
            [user(120, isMeta=True), assistant(125, model="claude-sonnet-5-5")],
        ]
        cw._SCANS.clear()
        for step in steps:
            self.append("".join(line + "\n" for line in step))
            incremental = cw.load_row(self.path, NOW)
            self.assertEqual(incremental, self.full_read())  # (this also leaves a fresh scan for the next step)
        row = cw.load_row(self.path, NOW)
        self.assertEqual(
            (row.title, row.first_prompt, row.model, row.cwd), ("Named", "first prompt", "claude-sonnet-5-5", "/work")
        )

    def test_unchanged_file_is_not_parsed_again(self):
        self.write(user(0), assistant(5))
        cw.load_row(self.path, NOW)
        with mock.patch.object(cw, "_ingest") as ingest:
            cw.load_row(self.path, NOW + timedelta(seconds=30))
        ingest.assert_not_called()

    def test_growth_parses_only_the_new_lines(self):
        self.write(user(0), assistant(5))
        cw.load_row(self.path, NOW)
        self.append(user(60) + "\n" + assistant(65) + "\n")
        with mock.patch.object(cw, "_ingest", wraps=cw._ingest) as ingest:
            row = cw.load_row(self.path, NOW)
        self.assertEqual(ingest.call_count, 2)
        self.assertEqual(row.state.anchor, (T0 + timedelta(seconds=60)).isoformat())

    def test_partial_last_line_is_not_lost_or_counted_twice(self):
        self.write(user(0), assistant(5))
        cw.load_row(self.path, NOW)
        second = assistant(65)
        self.append(user(60) + "\n" + second[:25])
        self.assertEqual(len(cw._read_scan(self.path).usage_records), 1)  # unfinished line: not yet a turn
        self.append(second[25:])  # complete JSON, no newline yet: counted on a copy
        self.assertEqual(len(cw._read_scan(self.path).usage_records), 2)
        self.assertEqual(len(cw._SCANS[str(self.path)].usage_records), 1)  # but not remembered
        self.append("\n")
        self.assertEqual(len(cw._read_scan(self.path).usage_records), 2)
        self.assertEqual(len(cw._SCANS[str(self.path)].usage_records), 2)

    def test_truncated_file_is_read_again(self):
        self.write(user(0, "old prompt"), assistant(5), user(60), assistant(65))
        cw.load_row(self.path, NOW)
        self.write(user(0, "new"), assistant(10))
        row = cw.load_row(self.path, NOW)
        self.assertEqual(row.first_prompt, "new")
        self.assertEqual(len(cw._SCANS[str(self.path)].usage_records), 1)

    def test_t3_thread_and_mentions_survive_incremental_reads(self):
        thread = "0123abcd-0000-4000-8000-0123456789ab"
        self.write(user(0, f'[T3 Code: the agent in T3 thread "{thread}" sent'), assistant(5))
        self.assertEqual(cw.load_row(self.path, NOW).parent_id, f"t3:{thread}")
        self.append(
            json.dumps({"type": "system", "entrypoint": "t3-code", "note": thread}) + "\n" + assistant(9) + "\n"
        )
        row = cw.load_row(self.path, NOW)
        self.assertEqual((row.parent_id, row.t3_threads), (f"t3:{thread}", (thread,)))

    def test_build_tree_forgets_files_that_left_the_window(self):
        self.write(user(0), assistant(5))
        now = datetime.now(UTC)
        os.utime(self.path, (now.timestamp(), now.timestamp()))
        cw.build_tree([self.dir], now, 3600, now.timestamp(), self.dir / "none.db")
        self.assertIn(str(self.path), cw._SCANS)
        cw.build_tree([self.dir], now, 3600, now.timestamp() + 7200, self.dir / "none.db")  # now 2h on: out of window
        self.assertNotIn(str(self.path), cw._SCANS)


class WatchChangeTests(TempCase):
    def roots(self):
        row = cw.load_row(self.path, NOW)
        return [cw.TreeNode(row)]

    def test_no_change_means_no_reload(self):
        self.write(user(0), assistant(5))
        roots = self.roots()
        seen = cw.watch_snapshot(roots)
        self.assertFalse(cw.files_changed(seen))

    def test_appended_line_is_noticed(self):
        self.write(user(0), assistant(5))
        roots = self.roots()
        seen = cw.watch_snapshot(roots)
        self.append(user(60) + "\n")
        self.assertTrue(cw.files_changed(seen))

    def test_line_written_between_the_read_and_the_snapshot_is_not_missed(self):
        self.write(user(0), assistant(5))
        roots = self.roots()
        self.append(user(60) + "\n")  # after the read, before the snapshot
        seen = cw.watch_snapshot(roots)
        self.assertTrue(cw.files_changed(seen))

    def test_deleted_file_counts_as_a_change(self):
        self.write(user(0), assistant(5))
        roots = self.roots()
        seen = cw.watch_snapshot(roots)
        self.path.unlink()
        self.assertTrue(cw.files_changed(seen))

    def test_subagent_meta_file_is_watched(self):
        sub = self.dir / "proj" / "parent" / "subagents" / "agent-x.jsonl"
        sub.parent.mkdir(parents=True)
        sub.write_text(user(0) + "\n" + assistant(5) + "\n")
        meta = sub.with_name("agent-x.meta.json")
        meta.write_text('{"agentType": "Explore", "finished": false}')
        roots = [cw.TreeNode(cw.load_row(sub, NOW))]
        seen = cw.watch_snapshot(roots)
        self.assertIn(meta, seen)
        meta.write_text('{"agentType": "Explore", "finished": true}')
        self.assertTrue(cw.files_changed(seen))

    def test_rows_without_a_path_are_ignored(self):
        thread = cw.TreeNode(cw.SessionRow("t", "p", "thread", "", None))
        self.assertEqual(cw.watch_snapshot([thread]), {})
        self.assertFalse(cw.files_changed({}))


class WatchLoopTests(TempCase):
    """The terminal --watch loop: stat every second, re-collect on a change, full rescan only every N seconds."""

    def run_loop(self, between_frames):
        """Run main() with a fake terminal that returns after len(between_frames) frames; list build_tree calls."""
        calls = []
        real = cw.build_tree
        script = list(between_frames)

        class FakeTerminal:
            def __init__(self, **_options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def size(self):
                return 100, 40

            def set_title(self, title):
                pass

            def draw(self, frame):
                pass

            def wait(self, timeout):
                if not script:
                    return "q"
                script.pop(0)()
                return None

        def counting(*args, **kwargs):
            calls.append(1)
            return real(*args, **kwargs)

        argv = [
            "--projects",
            str(self.dir),
            "--hours",
            "24",
            "--no-usage",
            "--no-auth",
            "--no-alerts",
            "--watch",
            "3600",
        ]
        with (
            mock.patch.object(cw.sys.stdout, "isatty", return_value=True),
            mock.patch.object(cw.term, "LiveTerminal", FakeTerminal),
            mock.patch.object(cw, "build_tree", counting),
        ):
            cw.main(argv)
        return len(calls)

    def test_reads_again_only_when_a_file_on_screen_changed(self):
        now = datetime.now(UTC)
        lines = user(0) + "\n" + assistant(0) + "\n"
        self.path.write_text(lines.replace(stamp(0), now.isoformat()))
        grow = lambda: self.append(assistant(1).replace(stamp(1), now.isoformat()) + "\n")  # noqa: E731
        idle = lambda: None  # noqa: E731
        # frame 1 reads (first frame); idle frames do not; the append makes the next frame read once
        self.assertEqual(self.run_loop([idle, idle]), 1)
        cw._SCANS.clear()
        self.assertEqual(self.run_loop([idle, grow, idle, idle]), 2)


if __name__ == "__main__":
    unittest.main()
