"""WARM-UP percent, TTL-drop flag, pace, alerts wiring, key handling, resume command and --tmux. Offline."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from claude_watch import alerts as al
from claude_watch import cli as cw
from claude_watch import estimate as est
from claude_watch import usage as pu

NOW = datetime(2026, 12, 7, 5, 0, 0, tzinfo=UTC)
# Sonnet 5.5 writes 5m cache at 1.25 x $2 per MTok, so 100k tokens cost $0.25 = 0.4% at $0.625 per percent.
CAL = est.Calibration(0.625, 10.0, 40.0, 12, ())
MODEL = "claude-sonnet-5-5"


def state(remaining: int, tokens: int = 100_000, ttl: int = 300, previous: int | None = None) -> cw.CacheState:
    expires = (NOW + timedelta(seconds=remaining)).isoformat()
    return cw.CacheState(NOW.isoformat(), ttl, "5m", expires, remaining, remaining > 0, tokens, previous)


def row(sid: str = "aaaaaaaa-1", st: cw.CacheState | None = None, **kw) -> cw.SessionRow:
    kw.setdefault("model", MODEL)
    return cw.SessionRow(sid, "proj", kw.pop("title", "Title"), kw.pop("path", "/x"), st or state(3000), **kw)


def record(kind: str, at: datetime, **fields) -> dict:
    return {"type": kind, "timestamp": at.isoformat().replace("+00:00", "Z"), **fields}


def write_turn(at: datetime, bucket: str, model: str = MODEL, cwd: str | None = None) -> dict:
    usage = {"cache_creation": {bucket: 100}, "cache_creation_input_tokens": 100}
    extra = {"cwd": cwd} if cwd else {}
    return record("assistant", at, message={"model": model, "usage": usage}, **extra)


class WarmUpTests(unittest.TestCase):
    def cell(self, tokens: int, cal=CAL, remaining: int = 3000) -> str:
        return cw._warmup_text(row(st=state(remaining, tokens)), cal)

    def test_percent_has_one_decimal(self):
        self.assertEqual(self.cell(100_000), "≈0.4%")
        self.assertEqual(self.cell(1_000_000), "≈4.0%")

    def test_tiny_is_less_than_a_tenth(self):
        self.assertEqual(self.cell(1_000), "<0.1%")

    def test_falls_back_to_compact_tokens_without_calibration(self):
        self.assertEqual(self.cell(340_000, cal=None), "340k")
        self.assertEqual(self.cell(1_234_567, cal=None), "1.2M")
        self.assertEqual(self.cell(85, cal=None), "85")

    def test_unknown_model_is_priced_as_the_fallback(self):
        self.assertEqual(cw._warmup_text(row(model=""), CAL), "≈0.4%")

    def test_shown_for_warm_rows_in_grey_and_cold_rows_in_normal_colour(self):
        warm = cw.render_tree([cw.TreeNode(row(st=state(3000)))], NOW, True, 100, cal=CAL)
        cold = cw.render_tree([cw.TreeNode(row(st=state(-60)))], NOW, True, 100, cal=CAL)
        cell = f"{'≈0.4%':>{cw.COL_WARMUP}}"
        self.assertIn(f"{cw.GREY}{cell}{cw.RESET}", warm)
        self.assertIn(cell, cold)
        self.assertNotIn(f"{cw.GREY}{cell}", cold)

    def test_header_and_legend(self):
        text = cw.render_tree([cw.TreeNode(row())], NOW, False, 200, cal=CAL)
        self.assertIn("WARM-UP", text)
        self.assertNotIn("RE-CACHE", text)
        self.assertIn("WARM-UP ≈ share of the 5-hour session to re-warm", text)
        self.assertIn("estimated from 12 turns this window; assumes cost-weighted limits", text)

    def test_collapsed_cold_summary_sums_the_percent(self):
        parent = cw.TreeNode(row())
        for n in range(16):
            parent.children.append(cw.TreeNode(row(f"c{n:02d}", state(-60, 50_000), parent_id="aaaaaaaa-1")))
        out = cw.render_tree([parent], NOW, False, 100, cal=CAL, max_lines=9)
        self.assertIn("+16 cold  ≈3.2%", out)
        out = cw.render_tree([parent], NOW, False, 100, cal=None, max_lines=9)
        self.assertIn("+16 cold  800k", out)

    def test_json_keeps_tokens_and_adds_percent(self):
        data = cw.node_to_dict(cw.TreeNode(row(st=state(3000, 100_000))), CAL)
        self.assertEqual(data["state"]["recache_tokens"], 100_000)
        self.assertAlmostEqual(data["state"]["recache_percent"], 0.4)
        self.assertIsNone(cw.node_to_dict(cw.TreeNode(row()), None)["state"]["recache_percent"])

    def test_model_and_cwd_come_from_the_transcript(self):
        records = [
            write_turn(NOW, "ephemeral_5m_input_tokens", "claude-opus-5-5", cwd="/a"),
            write_turn(NOW, "ephemeral_5m_input_tokens", "<synthetic>"),
            write_turn(NOW, "ephemeral_5m_input_tokens", MODEL, cwd="/b"),
            write_turn(NOW, "ephemeral_5m_input_tokens", "<synthetic>"),
        ]
        self.assertEqual(cw.transcript_facts(records), (MODEL, "/b"))
        self.assertEqual(cw.transcript_facts([]), ("", ""))


class TtlDropTests(unittest.TestCase):
    def compute(self, *buckets: str) -> cw.CacheState:
        records = [write_turn(NOW - timedelta(minutes=10 - n), bucket) for n, bucket in enumerate(buckets)]
        scan = cw._Scan()
        for record in records:
            cw._ingest(scan, json.dumps(record).encode())
        state = cw._state_from_usage(scan.usage_records, NOW)
        assert state is not None
        return state

    def test_records_the_ttl_of_the_write_before_the_latest(self):
        dropped = self.compute("ephemeral_1h_input_tokens", "ephemeral_5m_input_tokens")
        self.assertEqual((dropped.ttl_seconds, dropped.previous_ttl_seconds), (300, 3600))
        self.assertIsNone(self.compute("ephemeral_5m_input_tokens").previous_ttl_seconds)
        self.assertEqual(
            self.compute("ephemeral_5m_input_tokens", "ephemeral_5m_input_tokens").previous_ttl_seconds, 300
        )

    def test_old_constructors_still_work(self):
        self.assertIsNone(cw.CacheState("a", 300, "5m", "e", 10, True, 0).previous_ttl_seconds)

    def test_marker_follows_the_time_in_orange(self):
        dropped = cw.TreeNode(row(st=state(200, previous=3600)))
        plain = cw.render_tree([dropped], NOW, False, 100, cal=CAL).split("\n")[3]
        self.assertRegex(plain, r"^\|  3m 20s ↓5m\s+WARM")
        coloured = cw.render_tree([dropped], NOW, True, 100, cal=CAL)
        self.assertIn(f"{cw.ORANGE}↓5m{cw.RESET}", coloured)
        for other in (state(200, ttl=3600, previous=3600), state(200, previous=300), state(200)):
            self.assertNotIn("↓5m", cw.render_tree([cw.TreeNode(row(st=other))], NOW, False, 100).split("\n")[3])

    def test_alert_rows_carry_it_and_the_alerter_fires(self):
        sent = []
        alerter = al.Alerter(send=lambda title, message: sent.append((title, message)) or True)
        dropped = cw.TreeNode(row(st=state(3000, previous=3600), title="Dev"))
        infos = cw.alert_rows([dropped], CAL)
        self.assertEqual(infos[0].previous_ttl_seconds, 3600)
        alerter.check(infos, NOW)
        self.assertEqual([title for title, _ in sent], ["Cache TTL dropped to 5m"])


class PaceTests(unittest.TestCase):
    def pace(self, label: str, used: float, elapsed: timedelta):
        length = cw.WINDOW_LENGTH[label]
        window = pu.Window(label, used, NOW + length - elapsed)
        return cw.project_pace(window, NOW)

    def test_linear_projection(self):
        self.assertAlmostEqual(self.pace("Session", 40, timedelta(hours=3)).projected, 40 * 5 / 3)
        self.assertAlmostEqual(self.pace("Week", 30, timedelta(days=3.5)).projected, 60)
        self.assertAlmostEqual(self.pace("Fable", 10, timedelta(days=1)).projected, 70)

    def test_too_young_a_window_gives_nothing(self):
        self.assertIsNone(self.pace("Session", 5, timedelta(minutes=14, seconds=59)))
        self.assertIsNotNone(self.pace("Session", 5, timedelta(minutes=15)))
        self.assertIsNone(self.pace("Week", 5, timedelta(hours=5, minutes=59)))
        self.assertIsNotNone(self.pace("Week", 5, timedelta(hours=6)))
        self.assertIsNone(self.pace("Fable", 5, timedelta(hours=5)))

    def test_nothing_for_unknown_over_or_finished_windows(self):
        self.assertIsNone(cw.project_pace(pu.Window("Session", None, NOW + timedelta(hours=1)), NOW))
        self.assertIsNone(cw.project_pace(pu.Window("Session", 50, None), NOW))
        self.assertIsNone(cw.project_pace(pu.Window("Other", 50, NOW + timedelta(hours=1)), NOW))
        self.assertIsNone(self.pace("Session", 100, timedelta(hours=3)))
        self.assertIsNone(cw.project_pace(pu.Window("Session", 50, NOW - timedelta(minutes=1)), NOW))

    def test_hit_time_is_when_the_rate_reaches_100(self):
        pace = self.pace("Session", 90, timedelta(hours=3))  # 30%/h: 100% after 3h20m
        self.assertGreater(pace.projected, 100)
        self.assertEqual(pace.hits_at, NOW + timedelta(minutes=20))
        self.assertIsNone(self.pace("Session", 60, timedelta(hours=3)).hits_at)

    def test_text_and_colours(self):
        text = lambda pace, colour=False: cw._pace_text(pace, NOW, colour)  # noqa: E731
        self.assertEqual(text(cw.Pace(78.4, None)), "pace 78%")
        self.assertEqual(text(cw.Pace(78.4, None), True), f"{cw.GREEN}pace 78%{cw.RESET}")
        self.assertEqual(text(cw.Pace(89.9, None), True), f"{cw.GREEN}pace 90%{cw.RESET}")
        self.assertEqual(text(cw.Pace(90, None), True), f"{cw.ORANGE}pace 90%{cw.RESET}")
        self.assertEqual(text(cw.Pace(100, None), True), f"{cw.ORANGE}pace 100%{cw.RESET}")
        hit = NOW + timedelta(minutes=20)
        self.assertEqual(text(cw.Pace(150, hit), True), f"{cw.RED}hits 100% ~{cw._when(hit, NOW)}{cw.RESET}")
        self.assertEqual(text(cw.Pace(150, hit)), f"hits 100% ~{cw._when(hit, NOW)}")
        self.assertEqual(text(None), "")

    def test_shown_on_session_week_and_fable_rows(self):
        view = pu.UsageView(
            (
                pu.Window("Session", 40, NOW + timedelta(hours=2)),
                pu.Window("Fable", 20, NOW + timedelta(days=3, hours=12)),
                pu.Window("Week", 63, NOW + timedelta(days=3)),
            ),
            NOW,
        )
        rows = cw.render_usage(view, NOW, 300, False, 120)
        self.assertRegex(rows[1], r"^\| Session .*pace 67%")
        self.assertRegex(rows[2], r"^\| Fable .*pace 40%")
        self.assertRegex(rows[3], r"^\| Week .*hits 100% ~")


class KeyTests(unittest.TestCase):
    def test_keys(self):
        s = cw.ViewState()
        self.assertTrue(cw.handle_key(s, "q").quit)
        self.assertTrue(cw.handle_key(s, "esc").quit)
        self.assertTrue(cw.handle_key(s, "r").reload)
        self.assertTrue(cw.handle_key(s, "y").copy)
        self.assertTrue(cw.handle_key(s, "c").hide_cold)
        self.assertFalse(cw.handle_key(cw.handle_key(s, "c"), "c").hide_cold)
        self.assertTrue(cw.handle_key(s, "?").show_help)
        self.assertFalse(cw.handle_key(cw.handle_key(s, "?"), "?").show_help)
        self.assertEqual(cw.handle_key(s, "j").move, 1)
        self.assertEqual(cw.handle_key(s, "down").move, 1)
        self.assertEqual(cw.handle_key(cw.handle_key(s, "k"), "up").move, -2)

    def test_other_keys_and_timeouts_change_nothing(self):
        s = cw.ViewState(hide_cold=True)
        for key in (None, "resize", "x", "left", "Q"):
            self.assertEqual(cw.handle_key(s, key), s)

    def test_handle_key_does_not_mutate(self):
        s = cw.ViewState()
        cw.handle_key(s, "c")
        self.assertFalse(s.hide_cold)

    def test_selection_moves_over_visible_rows_and_clamps(self):
        ids = ["a", "b", "c"]
        s = cw.resolve_selection(cw.ViewState(), ids)
        self.assertEqual(s.selected, "a")
        s = cw.resolve_selection(cw.handle_key(s, "j"), ids)
        self.assertEqual(s.selected, "b")
        s = cw.resolve_selection(cw.handle_key(cw.handle_key(cw.handle_key(s, "j"), "j"), "j"), ids)
        self.assertEqual((s.selected, s.move), ("c", 0))
        s = cw.resolve_selection(cw.handle_key(s, "k"), ids)
        self.assertEqual(s.selected, "b")
        s = cw.resolve_selection(cw.handle_key(cw.handle_key(cw.handle_key(s, "k"), "k"), "k"), ids)
        self.assertEqual(s.selected, "a")

    def test_selection_follows_the_row_when_the_order_changes(self):
        s = cw.resolve_selection(cw.ViewState(selected="b"), ["a", "b"])
        self.assertEqual(cw.resolve_selection(s, ["b", "a"]).selected, "b")
        self.assertEqual(cw.resolve_selection(s, ["x", "y"]).selected, "x")  # gone: back to the first
        self.assertIsNone(cw.resolve_selection(s, []).selected)

    def test_hide_cold_drops_cold_rows_but_keeps_a_cold_parent_with_a_warm_child(self):
        cold_parent = cw.TreeNode(row("cold-parent", state(-60)))
        cold_parent.children = [
            cw.TreeNode(row("warm-kid", state(60), parent_id="cold-parent")),
            cw.TreeNode(row("cold-kid", state(-60), parent_id="cold-parent")),
        ]
        warm = cw.TreeNode(row("warm-parent", state(60)))
        warm.children = [cw.TreeNode(row("cold-kid2", state(-60), parent_id="warm-parent"))]
        alone = cw.TreeNode(row("cold-alone", state(-60)))
        roots = [cold_parent, warm, alone]
        self.assertEqual(
            cw.selectable_ids(roots),
            ["cold-parent", "warm-kid", "cold-kid", "warm-parent", "cold-kid2", "cold-alone"],
        )
        self.assertEqual(cw.selectable_ids(roots, hide_cold=True), ["cold-parent", "warm-kid", "warm-parent"])
        self.assertEqual(len(roots[0].children), 2)  # the input is not changed
        text = cw.render_tree(roots, NOW, False, 100, hide_cold=True)
        self.assertNotIn("cold-kid", text)
        self.assertNotIn("cold-alo", text)

    def test_all_cold_with_cold_hidden_says_so(self):
        text = cw.render_tree([cw.TreeNode(row(st=state(-60)))], NOW, False, 100, hide_cold=True)
        self.assertIn("Every cache is cold (c shows them).", text)

    def test_selected_row_gets_the_subtle_background_across_the_row(self):
        roots = [cw.TreeNode(row("aaaaaaaa-1", state(200))), cw.TreeNode(row("bbbbbbbb-2", state(3000)))]
        lines = cw.render_tree(roots, NOW, True, 100, cal=CAL, selected="bbbbbbbb-2").split("\n")
        picked = [line for line in lines if cw.SELECT_BG in line and "bbbbbbbb" in line]
        self.assertEqual(len(picked), 1)
        self.assertEqual(cw.visible_width(picked[0]), 100)
        self.assertEqual(sum(cw.SELECT_BG in line for line in lines), 1)  # that row only
        self.assertEqual(cw.SELECT_BG, "\x1b[48;2;58;57;53m")  # #3a3935
        # Every colour reset inside the row restarts the background, so it is not cut short.
        body = picked[0].split(cw.SELECT_BG, 1)[1]
        # Only three resets do not restart it: the highlight's own end, the one box() adds before the
        # border, the border's.
        self.assertEqual(body.count(cw.RESET) - body.count(cw.RESET + cw.SELECT_BG), 3)
        self.assertNotIn(cw.SELECT_BG, cw.render_tree(roots, NOW, False, 100, selected="bbbbbbbb-2"))


class HintTests(unittest.TestCase):
    ROOTS = [cw.TreeNode(row(f"s{n}", state(3000 - n))) for n in range(4)]

    def lines(self, max_lines: int | None, hints=("q quit",)) -> list[str]:
        return cw.render_tree(self.ROOTS, NOW, False, 100, max_lines=max_lines, hints=hints).split("\n")

    def test_hints_sit_under_the_legend_when_there_is_room(self):
        out = self.lines(None)
        self.assertEqual(out[-1].strip(), "q quit")
        self.assertIn("TIME = left", "\n".join(out))

    def test_hints_are_dropped_first_then_the_legend(self):
        full = self.lines(None)
        self.assertNotIn("q quit", "\n".join(self.lines(len(full) - 1)))
        self.assertIn("TIME = left", "\n".join(self.lines(len(full) - 1)))
        self.assertIn("s3", "\n".join(self.lines(len(full) - 1)))  # all rows still there
        legend = len(cw._legend(None, 100))
        short = self.lines(len(full) - 1 - legend)
        self.assertNotIn("TIME = left", "\n".join(short))
        self.assertEqual(len(short), len(full) - 1 - legend)

    def test_compose_adds_the_key_hint_and_help_line_only_in_live_mode(self):
        kw = dict(now=NOW, width=120, colour=False, roots=self.ROOTS, cal=CAL)
        self.assertNotIn("q quit", cw.compose_frame(**kw))
        live = cw.compose_frame(ui=cw.ViewState(), **kw)
        self.assertIn("c hide cold", live)
        self.assertNotIn("q/esc quit", live)
        self.assertIn("q/esc quit", cw.compose_frame(ui=cw.ViewState(show_help=True), **kw))
        self.assertIn("c show cold", cw.compose_frame(ui=cw.ViewState(hide_cold=True), **kw))

    def test_alert_line_sits_under_the_title(self):
        out = cw.compose_frame(
            now=NOW, width=100, colour=True, roots=[], flash=cw.Flash("Cache expiring", cw.ORANGE)
        ).split("\n")
        self.assertEqual(out[1], "")  # the blank line under the banner
        self.assertEqual(out[2], f"{cw.ORANGE}Cache expiring{cw.RESET}")


class ResumeTests(unittest.TestCase):
    def test_top_level_session(self):
        r = row("sess-1", cwd="/home/me/src/proj")
        self.assertEqual(cw.resume_command(r), "cd /home/me/src/proj && claude --resume sess-1")

    def test_subagent_resumes_its_parent(self):
        r = row("agent-1", parent_id="parent-1", cwd="/p")
        self.assertEqual(cw.resume_command(r), "cd /p && claude --resume parent-1")

    def test_t3_session_resumes_itself_and_odd_paths_are_quoted(self):
        r = row("sess-2", parent_id="t3:abc", cwd="/a dir/it's")
        self.assertEqual(cw.resume_command(r), "cd '/a dir/it'\"'\"'s' && claude --resume sess-2")

    def test_nothing_to_resume_without_a_transcript_or_directory(self):
        self.assertIsNone(cw.resume_command(row(cwd="")))
        self.assertIsNone(cw.resume_command(row(path="", cwd="/p")))

    def test_find_row(self):
        parent = cw.TreeNode(row("p"))
        parent.children = [cw.TreeNode(row("k", parent_id="p"))]
        self.assertEqual(cw.find_row([parent], "k").session_id, "k")
        self.assertIsNone(cw.find_row([parent], "zz"))
        self.assertIsNone(cw.find_row([parent], None))


class AlertWiringTests(unittest.TestCase):
    def test_top_level_sessions_and_subagents_are_fed_to_the_alerter(self):
        parent = cw.TreeNode(row("p", state(200), title="Parent"))
        parent.children = [
            cw.TreeNode(row("k", state(200), parent_id="p", agent_type="gp", title="Check", running=True)),
            cw.TreeNode(row("old", state(-5), parent_id="p")),
        ]
        none = cw.TreeNode(cw.SessionRow("t3", "proj", "thread", "", None))
        sent = []
        alerter = al.Alerter(5, 0.1, send=lambda title, message: sent.append((title, message)) or True)
        infos = cw.alert_rows([parent, none], CAL)
        self.assertEqual([i.session_id for i in infos], ["p", "k", "old"])
        self.assertEqual(infos[1].title, "gp: Check [running]")
        self.assertAlmostEqual(infos[0].recache_percent, 0.4)
        fresh = alerter.check(infos, NOW)
        self.assertEqual(len(fresh), 2)  # the two warm rows; the cold one is skipped
        self.assertEqual(alerter.check(infos, NOW), [])  # fired once
        self.assertEqual(len(sent), 2)

    def test_default_thresholds_match_the_flags(self):
        parser_defaults = {"minutes": 5.0, "percent": 1.0}
        text = Path(cw.__file__).read_text()
        for needle in ('"--alert-minutes"', '"--alert-percent"', '"--no-alerts"', "default=5.0", "default=1.0"):
            self.assertIn(needle, text)
        self.assertEqual(al.Alerter().minutes_before, parser_defaults["minutes"])
        self.assertEqual(al.Alerter().min_percent, parser_defaults["percent"])


class TmuxTests(unittest.TestCase):
    def view(self, session=62.0, week=63.0, session_resets=NOW + timedelta(hours=1)) -> pu.UsageView:
        return pu.UsageView(
            (pu.Window("Session", session, session_resets), pu.Window("Week", week, NOW + timedelta(days=3))), NOW
        )

    def roots(self, *remaining: int) -> list[cw.TreeNode]:
        return [cw.TreeNode(row(f"s{n}", state(r))) for n, r in enumerate(remaining)]

    def test_soonest_warm_cache_and_both_percents_in_tmux_colours(self):
        line = cw.tmux_line(self.roots(3000, 200, -50), self.view(), NOW)
        self.assertEqual(
            line,
            f"cache #[fg=#{cw.RED_HEX}]3m 20s#[default] · S #[fg=#{cw.GREEN_HEX}]62%#[default]"
            f" · W #[fg=#{cw.GREEN_HEX}]63%#[default]",
        )
        self.assertEqual(cw.tmux_line(self.roots(1500), self.view(95, 80), NOW).count(f"#[fg=#{cw.ORANGE_HEX}]"), 2)
        self.assertIn(f"#[fg=#{cw.RED_HEX}]95%", cw.tmux_line(self.roots(1500), self.view(95), NOW))

    def test_one_line_no_ansi(self):
        for roots in (self.roots(100), self.roots(-100), []):
            line = cw.tmux_line(roots, self.view(), NOW)
            self.assertNotIn("\n", line)
            self.assertNotIn("\x1b", line)

    def test_all_cold_and_no_usage(self):
        self.assertEqual(cw.tmux_line(self.roots(-60), None, NOW), f"cache #[fg=#{cw.GREY_HEX}]cold#[default]")

    def test_a_window_that_has_reset_is_left_out(self):
        line = cw.tmux_line(self.roots(100), self.view(session_resets=NOW - timedelta(minutes=1)), NOW)
        self.assertNotIn("S ", line)
        self.assertIn("W ", line)

    def test_hash_in_text_is_doubled_but_style_codes_are_not(self):
        self.assertEqual(cw._tmux_text("a#b"), "a##b")
        self.assertEqual(cw._tmux_text("#1", cw.GREEN), f"#[fg=#{cw.GREEN_HEX}]##1#[default]")
        self.assertEqual(cw._tmux_text("x", cw.PURPLE), "x")  # not in the tmux palette: plain text

    def test_main_prints_one_line_without_network_auth_or_keychain(self):
        with tempfile.TemporaryDirectory() as tmp:
            projects = Path(tmp) / "projects"
            (projects / "-home-me-src-github-demo").mkdir(parents=True)
            now = datetime.now(UTC)
            turn = write_turn(now - timedelta(seconds=30), "ephemeral_1h_input_tokens")
            (projects / "-home-me-src-github-demo" / "s1.jsonl").write_text(json.dumps(turn) + "\n")
            cache = Path(tmp) / "usage.json"
            cache.write_text(
                json.dumps(
                    {
                        "fetched_at": now.isoformat(),
                        "data": {
                            "five_hour": {"utilization": 41.0, "resets_at": (now + timedelta(hours=2)).isoformat()},
                            "seven_day": {"utilization": 12.0, "resets_at": (now + timedelta(days=2)).isoformat()},
                        },
                    }
                )
            )
            buffer = io.StringIO()
            boom = AssertionError("must not be called")
            with (
                mock.patch.object(cw.plan_usage, "get_usage", side_effect=boom),
                mock.patch.object(cw.plan_usage, "read_token", side_effect=boom),
                mock.patch.object(cw.claude_auth, "read_login", side_effect=boom),
                mock.patch.object(cw.estimate, "calibrate", side_effect=boom),
                mock.patch("subprocess.run", side_effect=boom),
                redirect_stdout(buffer),
            ):
                code = cw.main(
                    [
                        "--tmux",
                        "--projects",
                        str(projects),
                        "--usage-cache",
                        str(cache),
                        "--t3-db",
                        str(Path(tmp) / "no"),
                    ]
                )
            self.assertEqual(code, 0)
            out = buffer.getvalue()
            self.assertEqual(out.count("\n"), 1)
            self.assertNotIn("\x1b", out)
            self.assertRegex(
                out, r"^cache #\[fg=#9DC55A\]59m \d\ds#\[default\] · S #\[fg=#9DC55A\]41%#\[default\] · W "
            )

    def test_read_cached_reads_only_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(pu.read_cached(Path(tmp) / "none.json"))
            cache = Path(tmp) / "u.json"
            cache.write_text(json.dumps({"fetched_at": NOW.isoformat(), "data": {"five_hour": {"utilization": 7}}}))
            with mock.patch.object(pu, "read_token", side_effect=AssertionError):
                got = pu.read_cached(cache)
            self.assertEqual(got.fetched_at, NOW)
            self.assertEqual(got.windows[0].used, 7.0)


class LegendTests(unittest.TestCase):
    def test_legend_lines_fit_the_width(self):
        for width in (40, 60, 100, 200):
            for cal in (CAL, None):
                self.assertTrue(all(cw.visible_width(line) <= width for line in cw._legend(cal, width)))


if __name__ == "__main__":
    unittest.main()


class HeadingTitleTests(unittest.TestCase):
    def test_markdown_heading_marker_is_dropped_from_titles(self):
        self.assertEqual(cw._strip_heading("# Feasibility check: x"), "Feasibility check: x")
        self.assertEqual(cw._strip_heading("### Plan"), "Plan")
        self.assertEqual(cw._strip_heading("#hashtag stays"), "#hashtag stays")
        self.assertEqual(cw._strip_heading("Fix #12"), "Fix #12")


class VersionFooterTests(unittest.TestCase):
    def test_version_sits_at_the_right_of_the_first_legend_line(self):
        from claude_watch import __version__

        for width in (60, 100, 179):
            line = cw._legend(None, width)[0]
            self.assertTrue(line.rstrip().endswith(f"v{__version__}"), (width, line))
            self.assertLessEqual(cw.visible_width(line), width)
