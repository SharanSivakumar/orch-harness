#!/usr/bin/env python3
"""Tests for the read-only quick monitor: state selection, SESSIONS (every window, on a private tmux server), PHASES,
SCHEDULE and MAIL (in a sandbox instance), and the frame's fit. Never a real rig, model or network."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmux_isolation  # noqa: E402,F401  — keeps ORCH_* and TMUX out of any process this suite starts; no tmux is run

from rich.console import Console  # noqa: E402

import monitor_tui  # noqa: E402
from monitor_tui import (  # noqa: E402
    _window_started,
    actionable_items,
    blocker_groups,
    next_candidates,
    next_cron_run,
    parse_cron_line,
    running_rows,
    session_rows,
)


def row(rid, state="WAITING", *, deps=None, gate=False, executor="opus"):
    return {
        "id": rid, "state": state, "unmet_deps": deps or [], "gate": gate,
        "executor": executor, "note": "", "plan": f"PHASE/{rid}_work/PLAN.md",
        "idle_secs": 0,
    }


def lane(name, rows, *, watcher=True, paused=False, stopped=False):
    return {
        "lane": name, "rows": rows, "watcher": watcher,
        "paused": paused, "stopped": stopped,
        "closed": sum(r["state"] == "CLOSED" for r in rows), "total": len(rows),
    }


class MonitorSelectionTest(unittest.TestCase):
    def test_running_and_next_use_the_successor_in_that_lane(self):
        a1 = row("a1", "RUNNING")
        a2 = row("a2", deps=["a1"])
        b1 = row("b1", "PENDING")
        lanes = [lane("A", [a1, a2]), lane("B", [b1])]
        snap = {"gates": []}
        self.assertEqual([("A", "a1")], [(lv["lane"], r["id"]) for lv, r in running_rows(lanes)])
        selected = next_candidates(lanes, snap, 5)
        self.assertEqual(["b1", "a2"], [item[1]["id"] for item in selected])
        self.assertEqual(["READY", "AFTER"], [item[2] for item in selected])

    def test_future_gate_is_not_an_actionable_approval(self):
        future = row("x2", deps=["x1"], gate=True, executor="manual")
        lanes = [lane("X", [future])]
        items, future_count = actionable_items(lanes, {"gates": []})
        self.assertEqual([], items)
        self.assertEqual(1, future_count)

    def test_ready_gate_needs_approval_and_open_manual_needs_operator(self):
        gate = row("x1", gate=True, executor="manual")
        lanes = [lane("X", [gate])]
        items, future_count = actionable_items(lanes, {"gates": []})
        self.assertEqual(("APPROVE", "x1", "orch approve x1"), items[0])
        self.assertEqual(0, future_count)

        items, _ = actionable_items(lanes, {"gates": ["GO_x1"]})
        self.assertEqual("MANUAL", items[0][0])

    def test_shared_dependencies_are_aggregated(self):
        candidates = [
            (lane("A", []), row("a1", deps=["c0", "ck0"]), "WAITING", "c0,ck0"),
            (lane("B", []), row("b1", deps=["c0", "ck0"]), "WAITING", "c0,ck0"),
        ]
        self.assertEqual(["c0,ck0 block 2 lane heads: A,B"], blocker_groups(candidates))



class MonitorSessionsTest(unittest.TestCase):
    """SESSIONS panel: cron next-run with the rig's date guards, quiet markers, window stamps, no crash when down."""

    G = '[ "$(date +\\%Y\\%m\\%d\\%H)" -lt 2026112318 -o "$(date +\\%Y\\%m\\%d\\%H)" -ge 2026112406 ]'

    def test_hourly_tick_inside_and_past_its_end_guard(self):
        spec = parse_cron_line(f'15 * * * * {self.G} && [ "$(date +\\%Y\\%m\\%d\\%H)" -le 2026112517 ] && tmux x   # why [ -le 1 ]')
        self.assertEqual(2026112517, spec["end"])
        self.assertEqual(datetime(2026, 11, 24, 18, 15), next_cron_run(spec, datetime(2026, 11, 24, 17, 20)))
        self.assertIsNone(next_cron_run(spec, datetime(2026, 11, 25, 17, 20)))

    def test_quiet_window_is_skipped(self):
        spec = parse_cron_line(f"*/10 * * * * {self.G} && run.sh")
        self.assertEqual(datetime(2026, 11, 24, 6, 0), next_cron_run(spec, datetime(2026, 11, 23, 17, 55)))

    def test_marker_commented_line_is_quiet_and_plain_comment_is_ignored(self):
        self.assertEqual("HOLD1124", parse_cron_line("#HOLD1124 */5 * * * * run.sh")["marker"])
        self.assertIsNone(parse_cron_line("# a note: 0 6 * * * run.sh"))

    def test_weekday_field_and_date_equality_guard(self):
        spec = parse_cron_line("*/10 8-20 * * 1-5 run.sh")
        self.assertEqual(datetime(2026, 11, 30, 8, 0), next_cron_run(spec, datetime(2026, 11, 28, 9, 0), 3 * 24 * 60))
        spec = parse_cron_line('30 7 * * * [ "$(date +\\%Y\\%m\\%d)" = 20261126 ] && run.sh')
        self.assertEqual(datetime(2026, 11, 26, 7, 30), next_cron_run(spec, datetime(2026, 11, 24, 17, 0), 3 * 24 * 60))

    def test_window_name_stamp_and_fallback(self):
        self.assertEqual(datetime(2026, 11, 24, 16, 13).timestamp(), _window_started("se20261124_1613", 5))
        self.assertEqual(datetime(2026, 11, 24, 9, 1, 2).timestamp(), _window_started("d20261124_090102", 5))
        self.assertEqual(5.0, _window_started("drv0955", 5))

    def test_configured_sessions_render_down_without_tmux(self):
        class Cfg:
            workspace = ROOT / "tests"
            data = {"monitor": {"sessions": [{"label": "X", "tmux": "orch-test-no-such-session-xyz"}]}}
        rows = session_rows(Cfg())
        self.assertEqual(["down"], [r["state"] for r in rows])



# -- helpers for the sandbox and the private tmux server ----------------------------------------------------------------
ORCH = ROOT / "bin" / "orch"


def render(renderable, width: int = 120) -> str:
    console = Console(file=io.StringIO(), width=width, record=True, color_system=None)
    console.print(renderable)
    return console.export_text()


def render_colour(renderable, width: int = 120) -> str:
    """The same frame with real colour escapes, to inspect which accents it uses."""
    out = io.StringIO()
    console = Console(file=out, width=width, color_system="standard", force_terminal=True)
    console.print(renderable)
    return out.getvalue()


class Sandbox:
    """A throwaway instance (`orch init` in its own git repo under /tmp); nothing outside it is written."""

    def __init__(self, name: str):
        self.root = Path(tempfile.mkdtemp(prefix=f"orch-mon-{name}-"))
        self.ws = self.root / "ws"
        self.inst = self.ws / "ORCH"
        self.ws.mkdir()
        git = ["git", "-C", str(self.ws), "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run(git[:3] + ["init", "-q"], check=True)
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "init"], check=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("ORCH_") or k == "ORCH_TEST_TMUX_DIR"}
        p = subprocess.run([str(ORCH), "init", str(self.inst), "--name", f"mon{name}", "--session",
                            f"orchmon{name}{os.getpid()}"], capture_output=True, text=True, env=env, cwd=str(self.ws))
        if p.returncode != 0:
            raise AssertionError(f"orch init failed: {p.stdout}{p.stderr}")

    def cfg(self, monitor: dict | None = None):
        from config_parser import load
        cfg = load(str(self.inst))
        if monitor is not None:
            cfg.data["monitor"] = monitor
        return cfg

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


class MonitorPhasesTest(unittest.TestCase):
    """PHASES: state, caps and use; the rest time from lib/phases.py (the engine's own test); when and why a phase
    rested or closed, from its record or, failing that, its history."""

    def setUp(self):
        monitor_tui._CACHE.clear()
        self.sbx = Sandbox("ph")
        self.addCleanup(self.sbx.cleanup)

    def test_no_fence_no_panel(self):
        self.assertIsNone(monitor_tui.phases_panel(self.sbx.cfg()))

    def test_open_phase_rest_time_is_the_engines_and_counts_down(self):
        import phases
        cfg = self.sbx.cfg()
        ok, msg = phases.open_phase(cfg, "P1", "days=2", ["r1"], "drill")
        self.assertTrue(ok, msg)
        ph = phases.load(cfg)["P1"]
        due = phases.rest_at(ph)
        # the engine's own test: the days cap holds from `due` and not a moment before (2 × 1.5 days, less the
        # 43 s usage()'s 3-place rounding gives)
        self.assertIn("days cap", phases.cap_reached(cfg, "P1", ph, now=due + 0.01))
        self.assertEqual("", phases.cap_reached(cfg, "P1", ph, now=due - 0.01))
        self.assertAlmostEqual(due - ph["opened_epoch"], 3 * 86400 - 43.2, delta=0.01)
        now = datetime.fromtimestamp(due) - timedelta(hours=5, minutes=7, seconds=30)
        text = render(monitor_tui.phases_panel(cfg, now))
        self.assertIn("P1", text)
        self.assertIn("open", text)
        self.assertIn("days 0", text)
        self.assertIn("/3 ", text, "the days cap's limit is caps.days × DAYS_FACTOR")
        self.assertIn("rounds r1", text)
        self.assertIn(f"rests {datetime.fromtimestamp(due):%a %d/%m %H:%M:%S}", text)
        self.assertIn("(in 5h07m)", text)
        later = render(monitor_tui.phases_panel(cfg, datetime.fromtimestamp(due) - timedelta(days=2, hours=1, seconds=30)))
        self.assertIn("(in 2d01h00m)", later)

    def test_open_phase_at_its_cap_says_it_rests_on_the_next_tick(self):
        import phases
        cfg = self.sbx.cfg()
        self.assertTrue(phases.open_phase(cfg, "P2", "days=1", [], "drill")[0])
        recs = phases.load(cfg)
        recs["P2"]["opened_epoch"] = time.time() - 2 * 86400
        phases.save(cfg, recs, "test", "backdate P2 for the drill")
        text = render(monitor_tui.phases_panel(cfg))
        self.assertIn("at its days cap", text)
        self.assertIn("rests on the engine's next tick", text)

    def test_rested_and_closed_say_when_and_why_from_the_record(self):
        import phases
        cfg = self.sbx.cfg()
        for pid in ("R1", "C1"):
            self.assertTrue(phases.open_phase(cfg, pid, "", [], "drill")[0])
        phases.set_state(cfg, "R1", "rest", by="owner", why="the Owner: pause for review")
        phases.set_state(cfg, "C1", "closed", by="owner", why="the Owner: chunk done")
        rec = phases.load(cfg)
        text = render(monitor_tui.phases_panel(cfg), width=160)
        self.assertIn(f"rested {datetime.strptime(rec['R1']['rested'], '%Y-%m-%d %H:%M:%S'):%d/%m %H:%M}", text)
        self.assertIn("the Owner: pause for review", text)
        self.assertIn(f"closed {datetime.strptime(rec['C1']['closed'], '%Y-%m-%d %H:%M:%S'):%d/%m %H:%M}", text)
        self.assertIn("the Owner: chunk done", text)
        self.assertNotIn("rests ", text, "a resting or closed phase has no rest countdown")

    def test_rest_without_its_fields_falls_back_to_the_history(self):
        import phases
        cfg = self.sbx.cfg()
        self.assertTrue(phases.open_phase(cfg, "H1", "", [], "drill")[0])
        recs = phases.load(cfg)
        recs["H1"]["state"] = "rest"
        phases.save(cfg, recs, "owner", "H1 open -> rest: rested by hand for the drill")
        hist_ts = phases.history(cfg)[-1]["ts"]
        text = render(monitor_tui.phases_panel(cfg), width=160)
        self.assertIn(f"rested {datetime.strptime(hist_ts, '%Y-%m-%d %H:%M:%S'):%d/%m %H:%M}", text)
        self.assertIn("rested by hand for the drill", text)


class MonitorScheduleTest(unittest.TestCase):
    """SCHEDULE: <instance>/SCHEDULE.tsv by default (monitor.schedule_file overrides; off hides it), the next events
    with countdowns and the last 3 past ones; a missing file is one line; a malformed line is shown, never a crash."""

    NOW = datetime(2026, 11, 27, 10, 0)
    TEXT = ("# when\tlabel\tby\n"
            "2026-11-27 09:00\tpast one\tlead\n"
            "2026-11-26 09:00\tpast oldest\tlead\n"
            "2026-11-27 08:00\tpast two\tlead\n"
            "2026-11-27 09:30\tpast three\tdriver\n"
            "2026-11-27 11:00\trig stop (VM halt)\tlead\n"
            "2026-11-27 13:30\treview rr-c1 launch\tlead-b\n"
            "2026-12-01 17:28\tVM off\towner\n"
            "\n"
            "2026-13-01 10:00\tbad month\tlead\n"
            "2026-11-28 10:00 only two fields\tlead\n"
            "tomorrow\tno date\tlead\n")

    def setUp(self):
        monitor_tui._CACHE.clear()
        self.sbx = Sandbox("sc")
        self.addCleanup(self.sbx.cleanup)

    def test_parse_skips_comments_sorts_and_names_malformed_lines(self):
        events, bad = monitor_tui.parse_schedule(self.TEXT)
        self.assertEqual(["past oldest", "past two", "past one", "past three", "rig stop (VM halt)",
                          "review rr-c1 launch", "VM off"], [e[1] for e in events])
        self.assertEqual([10, 11, 12], [n for n, _, _ in bad])
        self.assertEqual(["when (a real date and time)", "when (YYYY-MM-DD HH:MM)",
                          "when (YYYY-MM-DD HH:MM)"], [f for _, _, f in bad])

    def test_panel_shows_next_with_countdowns_last_three_past_and_malformed(self):
        (self.sbx.inst / "SCHEDULE.tsv").write_text(self.TEXT)
        text = render(monitor_tui.schedule_panel(self.sbx.cfg(), self.NOW), width=140)
        self.assertIn("SCHEDULE.tsv", text)
        for label, left in (("rig stop (VM halt)", "in 1h00m"), ("review rr-c1 launch", "in 3h30m"),
                            ("VM off", "in 4d07h28m")):
            line = next(x for x in text.splitlines() if label in x)
            self.assertIn(left, line)
        for label, ago in (("past two", "2h00m ago"), ("past one", "1h00m ago"), ("past three", "30m ago")):
            line = next(x for x in text.splitlines() if label in x)
            self.assertIn(ago, line)
        self.assertNotIn("past oldest", text, "only the last 3 past events")
        self.assertEqual(3, text.count("malformed"))
        self.assertIn("line 10 malformed", text)

    def test_next_count_is_configurable_and_the_rest_are_counted(self):
        (self.sbx.inst / "SCHEDULE.tsv").write_text(self.TEXT)
        text = render(monitor_tui.schedule_panel(self.sbx.cfg({"schedule_next": 1, "schedule_past": 0}), self.NOW))
        self.assertIn("rig stop (VM halt)", text)
        self.assertNotIn("review rr-c1 launch", text)
        self.assertIn("… 2 more upcoming", text)
        self.assertNotIn("ago", text)

    def test_missing_file_is_one_line_and_the_override_is_read(self):
        text = render(monitor_tui.schedule_panel(self.sbx.cfg(), self.NOW))
        self.assertIn("no schedule file (SCHEDULE.tsv)", text)
        self.assertEqual(3, len(text.strip().splitlines()), "a border, one line, a border")
        (self.sbx.inst / "plan").mkdir()
        (self.sbx.inst / "plan" / "dates.tsv").write_text("2026-11-27 12:00\tfrom the override\tlead\n")
        text = render(monitor_tui.schedule_panel(self.sbx.cfg({"schedule_file": "plan/dates.tsv"}), self.NOW))
        self.assertIn("from the override", text)
        absolute = self.sbx.root / "elsewhere.tsv"
        absolute.write_text("2026-11-27 12:00\tabsolute path\tlead\n")
        text = render(monitor_tui.schedule_panel(self.sbx.cfg({"schedule_file": str(absolute)}), self.NOW))
        self.assertIn("absolute path", text)
        self.assertIsNone(monitor_tui.schedule_panel(self.sbx.cfg({"schedule_file": False}), self.NOW))

    def test_a_binary_or_garbled_file_never_crashes(self):
        (self.sbx.inst / "SCHEDULE.tsv").write_bytes(b"\xff\xfe\x00garbage\t\t\n2026-11-27 12:00\tok\tlead\n")
        text = render(monitor_tui.schedule_panel(self.sbx.cfg(), self.NOW))
        self.assertIn("ok", text)
        self.assertIn("line 1 malformed", text)


class MonitorMailTest(unittest.TestCase):
    """MAIL: unread and total per mailbox in state/mail/, the newest message's time and a live wait; never the text."""

    SECRET = "zebra-quartz-text"

    def setUp(self):
        monitor_tui._CACHE.clear()
        self.sbx = Sandbox("ml")
        self.addCleanup(self.sbx.cleanup)
        self.box = self.sbx.inst / "state" / "mail"

    def _write(self, who: str, stamps, read: int):
        self.box.mkdir(parents=True, exist_ok=True)
        with open(self.box / f"{who}.jsonl", "w") as fh:
            for i, ts in enumerate(stamps, 1):
                fh.write(json.dumps({"id": f"{who}-{i}", "ts": ts, "from": "x", "to": who, "kind": "info",
                                     "text": f"{self.SECRET} {i}"}) + "\n")
        (self.box / f"{who}.cursor").write_text(str(read))

    def test_counts_newest_and_wait_never_text(self):
        today = datetime.now().strftime("%Y-%m-%d")
        self._write("lead", [f"{today} 09:00:00", f"{today} 09:45:10", f"{today} 08:00:00"], 1)
        self._write("driver", ["2026-11-20 07:05:00"], 1)
        (self.box / "driver.waiting").write_text(str(os.getpid()))
        rows = {r["box"]: r for r in monitor_tui.mail_rows(self.sbx.cfg())}
        self.assertEqual((2, 3, f"{today} 09:45:10", False),
                         (rows["lead"]["unread"], rows["lead"]["total"], rows["lead"]["newest"], rows["lead"]["waiting"]))
        self.assertEqual((0, 1, True), (rows["driver"]["unread"], rows["driver"]["total"], rows["driver"]["waiting"]))
        text = render(monitor_tui.mail_panel(self.sbx.cfg(), 120))
        self.assertIn("2 unread", text)
        lead = next(x for x in text.splitlines() if "lead" in x)
        self.assertIn(" 2/3", lead)
        self.assertIn("09:45", lead)
        self.assertIn("20/11 07:05", text)
        self.assertIn("wait", text.split("driver", 1)[1][:40])
        self.assertNotIn(self.SECRET, text, "never a message's text")
        compact = render(monitor_tui.mail_panel(self.sbx.cfg(), 120, compact=True))
        self.assertIn("lead", compact)
        self.assertIn("driver", compact, "a live wait stays in the compact view")

    def test_no_directory_hides_an_empty_one_says_so_and_ORCH_MAIL_DIR_is_used(self):
        shutil.rmtree(self.box, ignore_errors=True)
        self.assertIsNone(monitor_tui.mail_panel(self.sbx.cfg(), 120))
        self.box.mkdir(parents=True)
        self.assertIn("no mailboxes", render(monitor_tui.mail_panel(self.sbx.cfg(), 120)))
        other = self.sbx.root / "othermail"
        other.mkdir()
        (other / "elsewhere.jsonl").write_text(json.dumps({"ts": "2026-11-27 10:00:00", "text": "x"}) + "\n")
        old = os.environ.get("ORCH_MAIL_DIR")
        os.environ["ORCH_MAIL_DIR"] = str(other)
        try:
            self.assertIn("elsewhere", render(monitor_tui.mail_panel(self.sbx.cfg(), 120)))
        finally:
            if old is None:
                os.environ.pop("ORCH_MAIL_DIR", None)
            else:
                os.environ["ORCH_MAIL_DIR"] = old


class MonitorPaneViewTest(unittest.TestCase):
    """The per-window reading of a pane's text: busy, waiting on a usage limit, idle; the last output line."""

    def setUp(self):
        self.mcfg = monitor_tui.monitor_config(type("Cfg", (), {"data": {}})())

    def test_claude_like_footer_is_not_the_last_output(self):
        lines = ["● wrote the plan", "✻ Running the suite… (42s)", "─" * 40, "❯", "─" * 40, "  up 3m 7d 40%",
                 "  ⏵⏵ auto mode on · esc to interrupt"]
        self.assertEqual(("busy", "✻ Running the suite… (42s)"), monitor_tui.pane_view(lines, self.mcfg))

    def test_limit_idle_and_busy_beats_limit(self):
        self.assertEqual("limit", monitor_tui.pane_view(
            ["● working", "Claude usage limit reached. Your limit will reset at 3pm"], self.mcfg)[0])
        self.assertEqual("limit", monitor_tui.pane_view(["5-hour limit reached ∙ resets 3pm"], self.mcfg)[0])
        self.assertEqual(("idle", "$ ls done"), monitor_tui.pane_view(["output", "$ ls done"], self.mcfg))
        self.assertEqual("busy", monitor_tui.pane_view(
            ["a note on the usage limit", "✻ Thinking… (esc to interrupt)"], self.mcfg)[0])

    def test_only_the_tail_is_read_and_regexes_are_configurable(self):
        lines = ["esc to interrupt (old)"] + [f"line {i}" for i in range(20)]
        self.assertEqual("idle", monitor_tui.pane_view(lines, self.mcfg)[0], "pane_lines bounds the read")
        cfg = type("Cfg", (), {"data": {"monitor": {"busy_regex": "WORKING", "pane_lines": "x",
                                                    "limit_regex": "(unclosed"}}})()
        mcfg = monitor_tui.monitor_config(cfg)
        self.assertEqual(10, mcfg["pane_lines"])
        self.assertEqual(2, len(mcfg["problems"]), mcfg["problems"])
        self.assertEqual("busy", monitor_tui.pane_view(["x", "WORKING on it"], mcfg)[0])
        self.assertEqual("limit", monitor_tui.pane_view(["usage limit reached"], mcfg)[0], "a bad regex: the default")
        mcfg = monitor_tui.monitor_config(type("Cfg", (), {"data": {"monitor": {"busy_regex": ""}}})())
        self.assertEqual("idle", monitor_tui.pane_view(["esc to interrupt"], mcfg)[0], "'' never matches")


def _window(i: int, name: str, created: int, *, command: str = "sleep", dead: bool = False,
            active: bool = False) -> dict:
    return {"index": i, "name": name, "id": f"%{i}", "activity": created + 60, "command": command,
            "active": active, "dead": dead, "pid": 0}


class MonitorWindowsTest(unittest.TestCase):
    """SESSIONS rendering from a stub window list: every role window with its state and last line; the engine's own
    session is one summary line. No tmux command runs here (the row's fence), and the panel is read-only by design."""

    @classmethod
    def setUpClass(cls):
        cls.sbx = Sandbox("win")
        cls.engine = cls.sbx.cfg().tmux_session

    @classmethod
    def tearDownClass(cls):
        cls.sbx.cleanup()

    def setUp(self):
        monitor_tui._CACHE.clear()
        now = int(time.time())
        self.roles = "roles"
        role_wins = [
            _window(0, "plain", now - 3600, active=True),
            _window(1, "busy", now - 3500, command="claude"),
            _window(2, "limited", now - 3400, command="claude"),
            _window(3, "boxed", now - 3300),
            _window(4, "gone", now - 3200, dead=True),
        ]
        engine_wins = [_window(0, "control", now - 3600, active=True),
                       _window(1, "row7", now - 3500)]
        self.snap = {
            self.roles: {"created": now - 4000, "windows": role_wins},
            self.engine: {"created": now - 4000, "windows": engine_wins},
        }
        self.panes = {
            "%0": ["first line", "hello last line"],
            "%1": ["● did a thing", "✻ Working… (esc to interrupt)"],
            "%2": ["Claude usage limit reached. Your limit will reset at 3pm"],
            "%3": ["result 42", "────────────────", "❯ ", "────────────────", "  up 3m",
                   "  ⏵⏵ auto mode on (shift+tab to cycle)"],
            "%4": ["bye"],
            "%5": ["ctl"],
            "%6": ["row seven output"],
        }
        self._snap, self._pane = monitor_tui.tmux_snapshot, monitor_tui.pane_lines
        self._run = monitor_tui._run
        monitor_tui.tmux_snapshot = lambda: self.snap
        monitor_tui.pane_lines = lambda target: self.panes.get(target)
        self.addCleanup(self._restore)
        self.cfg = self.sbx.cfg({"sessions": [{"label": "roles", "tmux": self.roles},
                                              {"label": "engine", "tmux": self.engine},
                                              {"label": "gone", "tmux": "orch-test-no-such-session-xyz"}]})

    def _restore(self):
        monitor_tui.tmux_snapshot, monitor_tui.pane_lines = self._snap, self._pane
        monitor_tui._CACHE.clear()

    def test_every_role_window_with_its_state_and_last_line(self):
        rows = {r["label"]: r for r in monitor_tui.session_rows(self.cfg)}
        wins = {w["name"]: w for w in rows["roles"]["windows"]}
        self.assertEqual(["plain", "busy", "limited", "boxed", "gone"], [w["name"] for w in rows["roles"]["windows"]])
        self.assertEqual({"plain": "idle", "busy": "busy", "limited": "limit", "boxed": "idle", "gone": "dead"},
                         {k: w["state"] for k, w in wins.items()})
        self.assertEqual("hello last line", wins["plain"]["last"])
        self.assertEqual("result 42", wins["boxed"]["last"], "the footer below the input box is not output")
        self.assertEqual("✻ Working… (esc to interrupt)", wins["busy"]["last"])
        self.assertFalse(wins["gone"]["alive"])
        self.assertEqual("sleep", wins["plain"]["command"])
        self.assertRegex(wins["plain"]["runtime"], r"^\d+(m|h)", "run time from the session start")
        self.assertEqual(["control", "row7"], [w["name"] for w in rows["engine"]["windows"]],
                         "session_rows still reads the engine's windows")
        self.assertEqual("down", rows["gone"]["state"])

    def test_panel_shows_roles_and_one_engine_summary_and_folds_idle_ones_when_compact(self):
        text = render(monitor_tui.sessions_panel(self.cfg, 140), width=140)
        for name in ("plain", "busy", "limited", "boxed", "gone"):
            self.assertIn(name, text)
        self.assertIn("sleep", text)
        self.assertNotIn("last output", text.lower())
        self.assertNotIn("hello last line", text)
        self.assertIn("5 windows · 1 busy · 1 limit · 1 dead", text)
        self.assertIn("missing", next(x for x in text.splitlines() if "no-such-session" in x))
        engine_line = next(x for x in text.splitlines() if "engine" in x)
        self.assertIn("2 windows", engine_line, "the engine's row windows are one summary line")
        self.assertNotIn("control", text, "engine row windows are not listed in SESSIONS")
        self.assertNotIn("row7", text)
        compact = render(monitor_tui.sessions_panel(self.cfg, 140, compact=True), width=140)
        self.assertIn("idle (2): plain boxed", compact)
        self.assertNotIn("idle (2): control row7", compact)
        self.assertIn("busy", next(x for x in compact.splitlines() if " busy " in x))

    def test_the_panel_makes_no_tmux_or_process_call(self):
        def forbidden(cmd):
            raise AssertionError(f"the monitor called a process: {cmd}")
        monitor_tui._run = forbidden
        try:
            text = render(monitor_tui.sessions_panel(self.cfg, 140), width=140)
        finally:
            monitor_tui._run = self._run
        self.assertIn("plain", text)
        self.assertIn("2 windows", text)



class MonitorB1049Test(unittest.TestCase):
    """The row's bar: role windows only in SESSIONS, one engine summary line, every running row still in RUNNING,
    at most three accent colours, and a malformed SCHEDULE line named with its field. A stub window list only."""

    @classmethod
    def setUpClass(cls):
        cls.sbx = Sandbox("b49")
        cls.engine = cls.sbx.cfg().tmux_session

    @classmethod
    def tearDownClass(cls):
        cls.sbx.cleanup()

    def setUp(self):
        monitor_tui._CACHE.clear()
        now = int(time.time())
        roles = ["lead-a", "driver-a", "lead-b", "cert"]
        self.snap = {"roles": {"created": now - 7200,
                               "windows": [_window(i, n, now - 7000 + i, command="claude", active=i == 0)
                                           for i, n in enumerate(roles)]}}
        eng = []
        panes = {}
        for i in range(10):
            name = f"r{i}"
            busy = i < 3
            eng.append(_window(10 + i, name, now - 6000 + i, command="claude" if busy else "sleep", active=i == 0))
            panes[f"%{10 + i}"] = (["✻ Working… (esc to interrupt)"] if busy else ["idle prompt"])
        # role panes share the %0..%3 ids and are overwritten below by the engine's own map; roles are idle here
        for i in range(4):
            panes[f"%{i}"] = ["role output"]
        self.snap[self.engine] = {"created": now - 7200, "windows": eng}
        self.panes = panes
        self._snap, self._pane, self._run = monitor_tui.tmux_snapshot, monitor_tui.pane_lines, monitor_tui._run
        monitor_tui.tmux_snapshot = lambda: self.snap
        monitor_tui.pane_lines = lambda target: self.panes.get(target)
        self.addCleanup(self._restore)
        self.cfg = self.sbx.cfg({"sessions": [
            {"label": "roles", "tmux": "roles"},
            {"label": "engine", "tmux": self.engine},
            {"label": "cert", "tmux": "orch-test-no-such-session-xyz"},
        ]})

    def _restore(self):
        monitor_tui.tmux_snapshot, monitor_tui.pane_lines, monitor_tui._run = self._snap, self._pane, self._run
        monitor_tui._CACHE.clear()

    def test_sessions_lists_the_role_windows_and_one_engine_summary(self):
        text = render(monitor_tui.sessions_panel(self.cfg, 140), width=140)
        for name in ("lead-a", "driver-a", "lead-b", "cert"):
            self.assertIn(name, text)
        self.assertIn("4 windows", text)
        engine_line = next(x for x in text.splitlines() if "engine" in x)
        self.assertIn("10 windows", engine_line)
        self.assertIn("3 busy", engine_line)
        for i in range(10):
            self.assertNotIn(f"r{i}", text, "engine row windows are not listed in SESSIONS")
        missing = next(x for x in text.splitlines() if "no-such-session" in x)
        self.assertIn("missing", missing, "a configured role session that is absent is shown as missing")

    def test_every_running_row_still_appears_in_running(self):
        from state_resolver import Resolver
        rows = [row(f"r{i}", "RUNNING", executor="opus") for i in range(10)]
        lanes = [lane("Q", rows)]
        res = Resolver(self.cfg, tmux=False)
        text = render(monitor_tui.running_panel(res, lanes, width=140), width=140)
        for i in range(10):
            self.assertIn(f"r{i}", text)

    def test_the_coloured_frame_uses_only_the_three_accents(self):
        import re
        from state_resolver import Resolver
        (self.sbx.inst / "SCHEDULE.tsv").write_text(
            f"{(datetime.now() + timedelta(hours=1)):%Y-%m-%d %H:%M}\tok\tlead\n"
            "2026-13-01 10:00\tbad month\tlead\n")
        rows = [row(f"r{i}", "RUNNING", executor="opus") for i in range(10)]
        snap = {"name": "b49", "gates": [], "leases": {},
                "lanes": [lane("Q", rows)]}
        res = Resolver(self.cfg, tmux=False)
        res.resolve = lambda: snap
        out = render_colour(monitor_tui.build(res, [], 5, width=140), width=140)
        colours = set()
        for seq in re.findall(r"\x1b\[([0-9;]*)m", out):
            parts = [int(p) for p in seq.split(";") if p.isdigit()]
            for i, n in enumerate(parts):
                if 30 <= n <= 37 or 90 <= n <= 97:
                    colours.add(n)
                elif n in (38, 48) and i + 2 < len(parts) and parts[i + 1] == 5:
                    colours.add(parts[i + 2])
        self.assertTrue(colours <= {31, 32, 90}, f"only red, green and grey: {sorted(colours)}")
        self.assertEqual({31, 32, 90}, colours, "a fault, an ok and a secondary accent are used")

    def test_a_malformed_schedule_line_names_the_line_and_the_field(self):
        events, bad = monitor_tui.parse_schedule("2026-11-28 10:00\tlead\n")
        self.assertEqual([(1, "2026-11-28 10:00\tlead", "3 tab-separated columns")], bad)
        (self.sbx.inst / "SCHEDULE.tsv").write_text("2026-11-28 10:00\tlead\n")
        frame = render(monitor_tui.schedule_panel(self.cfg, datetime(2026, 11, 27, 10, 0)), width=140)
        self.assertIn("line 1 malformed", frame)
        self.assertIn("could not read 3 tab-separated columns", frame)


class MonitorFrameTest(unittest.TestCase):
    """The whole frame: the new panels beside the old ones, `--once` in full, the live view's fit to a terminal."""

    def setUp(self):
        monitor_tui._CACHE.clear()
        self.sbx = Sandbox("fr")
        self.addCleanup(self.sbx.cleanup)

    def test_once_has_every_panel_and_the_fit_shrinks_the_frame(self):
        import phases
        from state_resolver import Resolver
        cfg = self.sbx.cfg()
        self.assertTrue(phases.open_phase(cfg, "F1", "days=3", [], "drill")[0])
        (self.sbx.inst / "SCHEDULE.tsv").write_text(
            "".join(f"{(datetime.now() + timedelta(hours=h)):%Y-%m-%d %H:%M}\tevent {h}\tlead\n" for h in range(1, 9)))
        mail = self.sbx.inst / "state" / "mail"
        mail.mkdir(parents=True)
        for i in range(8):
            (mail / f"box{i}.jsonl").write_text(json.dumps({"ts": "2026-11-27 10:00:00", "text": "t"}) + "\n")
            (mail / f"box{i}.cursor").write_text("1")
        cfg = self.sbx.cfg({"sessions": [{"label": "x", "tmux": "orch-test-no-such-session-xyz"}]})
        full = render(monitor_tui.build(Resolver(cfg), [], 5, width=120), width=120)
        for title in ("PHASES", "SCHEDULE", "RUNNING", "SESSIONS", "NEEDS YOU", "HELD UP"):
            self.assertIn(title, full)
        self.assertNotIn("MAIL", full, "mail panel is omitted from the main monitor frame")
        self.assertNotIn("LANES", full, "lanes panel is omitted from the main monitor frame")
        self.assertIn("rests ", full)
        self.assertIn("event 8", full, "all upcoming schedule events are shown when space allows")
        tall = len(full.splitlines())
        fit = render(monitor_tui.build(Resolver(cfg), [], 5, width=120, fit_lines=tall - 4), width=120)
        self.assertLess(len(fit.splitlines()), tall)
        self.assertNotIn("event 8", fit, "when space runs out, schedule trims to fit")
        for w in (80, 64):
            narrow = render(monitor_tui.build(Resolver(cfg), [], 5, width=w), width=w)
            self.assertTrue(all(len(x) <= w for x in narrow.splitlines()), f"nothing wider than {w}")


class MonitorRunningAndLayoutTest(unittest.TestCase):
    """RUNNING shows uptime, executor model and task across widths, wraps cleanly on small terminals, and stays full."""

    def setUp(self):
        monitor_tui._CACHE.clear()
        self.sbx = Sandbox("run")
        self.addCleanup(self.sbx.cleanup)

    def test_executor_model_resolves_pinned_variant_and_fallback(self):
        cfg = self.sbx.cfg()
        cfg.data["executors"]["models"] = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-4-6"}
        cfg.data["executors"]["variants"] = {
            "opencode_alt": {"base": "opencode", "model": "provider/alt-model"},
            "opus_hi": {"base": "opus"},
        }
        self.assertEqual("claude-opus-5-5", monitor_tui.executor_model(cfg, "opus"))
        self.assertEqual("provider/alt-model", monitor_tui.executor_model(cfg, "opencode_alt"))
        self.assertEqual("claude-opus-5-5", monitor_tui.executor_model(cfg, "opus_hi"))
        self.assertEqual("", monitor_tui.executor_model(cfg, "mock"))

    def test_running_panel_shows_uptime_model_and_wraps_on_small_terminals(self):
        from state_resolver import Resolver
        cfg = self.sbx.cfg()
        cfg.data["executors"]["models"] = {"opus": "claude-opus-5-5"}
        (self.sbx.inst / "state" / "R1.window").write_text(f"@1 123 {int(time.time()) - 125}\n")
        r1 = row("R1", "RUNNING", executor="opus")
        r1["attempt"] = 2
        r1["plan"] = "rows/R1_clean_read_only_monitor_wrapping_nicely/PLAN.md"
        lanes = [lane("Q", [r1, row("R2", "WAITING", deps=["R1"])])]
        leases = {"cpu-test": {"owner": "R1", "since": "2026-11-27 10:00:00"}}
        res = Resolver(cfg, tmux=False)
        wide = render(monitor_tui.running_panel(res, lanes, width=140, leases=leases), width=140)
        self.assertIn("R1", wide)
        self.assertIn("opus", wide)
        self.assertIn("claude-opus-5-5", wide)
        self.assertIn("#2", wide)
        self.assertIn("cpu-test", wide)
        self.assertIn("clean read only monitor wrapping nicely", wide)
        self.assertNotIn("last output", wide.lower())
        self.assertRegex(wide, r"\b2m0[5-9]s\b")
        narrow = render(monitor_tui.running_panel(res, lanes, width=68, leases=leases), width=68)
        self.assertIn("R1", narrow)
        self.assertIn("claude-opus-5-5", narrow)
        self.assertIn("clean read only monitor wrapping nicely", narrow)
        self.assertIn("[cpu-test]", narrow)
        self.assertRegex(narrow, r"\b2m0[5-9]s\b")
        self.assertTrue(all(len(x) <= 68 for x in narrow.splitlines()))

    def test_task_label_and_row_leases_helpers(self):
        self.assertEqual("some neat task", monitor_tui.task_label({"id": "B99", "plan": "rows/B99_some_neat_task/PLAN.md"}))
        self.assertEqual("setup", monitor_tui.task_label({"id": "a1", "plan": "PHASE_A/setup/PLAN.md"}))
        self.assertEqual("—", monitor_tui.task_label({"id": "a1", "plan": ""}))
        self.assertEqual(
            {"R1": "cpu-test×2,merge"},
            monitor_tui.row_leases({
                "cpu-test": {"owner": "R1", "since": ""},
                "cpu-test#2": {"owner": "R1", "since": ""},
                "merge": {"owner": "R1", "since": ""},
            }),
        )

    def test_live_fit_keeps_running_rows_intact_while_compacting_schedule(self):
        from state_resolver import Resolver
        cfg = self.sbx.cfg({"sessions": [{"label": "x", "tmux": "orch-test-no-such-session-xyz"}]})
        cfg.data["executors"]["models"] = {"opus": "claude-opus-5-5"}
        (self.sbx.inst / "SCHEDULE.tsv").write_text(
            "".join(f"{(datetime.now() + timedelta(hours=h)):%Y-%m-%d %H:%M}\tevent {h}\tlead\n" for h in range(1, 9)))
        (self.sbx.inst / "state" / "R1.window").write_text(f"@1 123 {int(time.time()) - 65}\n")
        res = Resolver(cfg, tmux=False)
        fake_snap = {
            "name": "testrig", "gates": [], "leases": {},
            "lanes": [lane("Q", [row("R1", "RUNNING", executor="opus"), row("R2", "PENDING")])],
        }
        res.resolve = lambda: fake_snap
        fit = render(monitor_tui.build(res, [], 5, width=120, fit_lines=22), width=120)
        self.assertIn("claude-opus-5-5", fit, "RUNNING keeps model and uptime at level 1/2/3 fit")
        self.assertRegex(fit, r"\b1m0[5-9]s\b")
        self.assertNotIn("event 8", fit)
        self.assertNotIn("MAIL", fit)
        self.assertNotIn("LANES", fit)
        roomy = render(monitor_tui.build(res, [], 5, width=120, fit_lines=45), width=120)
        self.assertIn("event 8", roomy, "all schedule events show when terminal height allows")
        self.assertNotIn("more upcoming", roomy)


class MonitorLiveFitTest(unittest.TestCase):
    """the frame fills the terminal height it is given (no level jumps), and the live console follows the
    real terminal even when LINES/COLUMNS are in the environment. Stub state and stub window lists; no tmux."""

    def setUp(self):
        monitor_tui._CACHE.clear()
        self.sbx = Sandbox("fit")
        self.addCleanup(self.sbx.cleanup)
        engine = f"orchmon-fit{os.getpid()}"
        self.cfg = self.sbx.cfg({"sessions": [
            {"label": "roles", "tmux": "roles"},
            {"label": "engine", "tmux": engine},
        ]})
        self.cfg.data.setdefault("executors", {})["models"] = {"opus": "claude-opus-5-5"}
        (self.sbx.inst / "SCHEDULE.tsv").write_text(
            "".join(f"{(datetime.now() + timedelta(hours=h)):%Y-%m-%d %H:%M}\tevent {h}\tlead\n"
                    for h in range(1, 9)))
        now = int(time.time())

        def win(i, sess, name, cmd):
            return {"index": i, "name": name, "id": f"@{sess}{i}", "activity": now - 30,
                    "command": cmd, "active": i == 1, "dead": False, "pid": 1000 + i}

        self._tmux = {
            "roles": {"created": now - 3600,
                      "windows": [win(i, "r", f"role{i}", "bash") for i in range(1, 5)]},
            engine: {"created": now - 3600,
                     "windows": [win(i, "e", f"r{i - 1:02d}", "opencode") for i in range(1, 17)]},
        }
        self._snap_fn, self._pane_fn = monitor_tui.tmux_snapshot, monitor_tui.pane_lines
        self._started_fn = monitor_tui.proc_started
        monitor_tui.tmux_snapshot = lambda: self._tmux
        monitor_tui.pane_lines = lambda target: []              # every window idle; no tmux call
        monitor_tui.proc_started = lambda pid: now - 3600        # no ps per window while measuring every height
        self.addCleanup(self._restore)

        self.ids = [f"r{i:02d}" for i in range(15)]
        rows_a = [row(i, "RUNNING", executor="opus") for i in self.ids[:8]]
        rows_b = [row(i, "RUNNING", executor="opus") for i in self.ids[8:]]
        self.lanes = [lane("A", rows_a + [row("a-next", "PENDING")]),
                      lane("B", rows_b + [row("b-next", "PENDING")])]
        # Task titles as long as the live rig's row directories, so at 100 cols RUNNING wraps exactly as it does in
        # the rig and the fit has to give rows back instead of leaving the terminal empty.
        title = ("PHASE/{id}_the_monitor_fills_the_terminal_it_has_and_gives_the_lines_back_"
                 "to_the_cards_in_a_fixed_order_of_priority/PLAN.md")
        for lv in self.lanes:
            for r in lv["rows"]:
                if r["state"] == "RUNNING":
                    r["plan"] = title.format(id=r["id"])
        import phases
        self.assertTrue(phases.open_phase(self.cfg, "P1", "days=7", [], "fit stub")[0])
        leases = {f"lease{i}": {"owner": f"r{i:02d}", "since": "2026-11-27 10:00:00"} for i in range(6)}
        self.snap = {"name": "case", "gates": [], "leases": leases, "lanes": self.lanes}
        from state_resolver import Resolver
        self.res = Resolver(self.cfg, tmux=False)
        self.res.resolve = lambda: self.snap

    def _restore(self):
        monitor_tui.tmux_snapshot, monitor_tui.pane_lines = self._snap_fn, self._pane_fn
        monitor_tui.proc_started = self._started_fn
        monitor_tui._CACHE.clear()

    def _build(self, width: int, fit_lines: int = 0):
        return monitor_tui.build(self.res, [], 5, width=width, fit_lines=fit_lines)

    def test_every_height_is_filled_without_a_level_jump(self):
        for width in (100, 150):
            full = monitor_tui.frame_height(self._build(width), width)
            used = []
            for height in range(20, full + 1):
                frame = self._build(width, fit_lines=height)
                used.append(monitor_tui.frame_height(frame, width))
                self.assertLessEqual(used[-1], height, f"w{width} h{height}: the frame must not overflow")
                self.assertGreaterEqual(used[-1], min(height, full) - 2,
                                        f"w{width} h{height}: the frame must fill the terminal")
            self.assertEqual(sorted(used), used, f"w{width}: height used must never fall as H grows")

    def test_every_running_row_is_shown_once_the_frame_can_hold_them(self):
        for width in (100, 150):
            full = monitor_tui.frame_height(self._build(width), width)
            header = monitor_tui.header_panel(self.snap, self.lanes, 0, 1.0, width=width)
            running = monitor_tui.running_panel(self.res, self.lanes, width)
            need = monitor_tui.frame_height(monitor_tui.Group(header, running), width)
            for height in range(need, full + 1):
                text = render(self._build(width, fit_lines=height), width=width)
                for rid in self.ids:
                    self.assertIn(rid, text, f"w{width} h{height}: RUNNING must stay whole, {rid} missing")

    def test_live_console_tracks_the_terminal_not_the_environment(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"LINES": "30", "COLUMNS": "80"}):
            with mock.patch("rich.console.os.get_terminal_size",
                            return_value=os.terminal_size((150, 60))):
                console = monitor_tui.live_console(no_color=True)
                self.assertEqual((150, 60), (console.size.width, console.size.height))


if __name__ == "__main__":
    unittest.main()
