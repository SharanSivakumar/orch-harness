#!/usr/bin/env python3
"""Two-lane drills (v4): a quick lane and a platform lane on one rig.

The framework side of the two-lane acceptance drill, in an isolated sandbox (own git repo, own private tmux
server, own instance, the `mock` executor only — no model, no network, never a real rig):

  01  dispatch order: scheduler.lane_priority serves the quick lane first, over a higher row prio
  02  lease waiting line: a quick-lane row takes a contended lease before a platform-lane row that queued earlier
  03  idle policy per round: a silent quick row is blocked; a platform row with the same silence is not
  04  blocked policy per round: a platform row's BLOCKED parks it (no halt, no critical page)
  05  planned hand-over: a fresh session on the same row, attempt + 1, uncharged; Continue names the state file;
      the cap refuses a second one; a lane with hand-over off refuses it
  06  interruption: the re-dispatched order carries the same Continue section
  07  metric line: a burst of accepts gives one scoreboard line each

    python3 -m unittest tests/test_two_lane.py -v
    KEEP=1 python3 -m unittest tests/test_two_lane.py   # keep the sandbox
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent
ORCH = HOME / "bin" / "orch"
sys.path.insert(0, str(HOME / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmux_isolation  # noqa: E402,F401  — a PRIVATE tmux server for every session this suite starts

SBX = Path(tempfile.mkdtemp(prefix="orch-2l-sbx-"))
SESSION = f"orch2l{os.getpid()}"
WS = SBX / "project" / "cycle"
INST = WS / "ORCH"
FAKE_HOME = SBX / "home"          # host-scope lease dir and waits.tsv land here, never in the user's home
STUBS = SBX / "stubs"
STUBS.mkdir(parents=True)
FAKE_HOME.mkdir()
for b in ("claude", "opencode", "agy", "codex", "hermes", "gemini"):
    (STUBS / b).write_text("#!/bin/sh\necho \"test stub: $0 refused\"; exit 97\n")
    (STUBS / b).chmod(0o755)
ENV = dict(os.environ, ORCH_INSTANCE=str(INST), ORCH_ALLOW_DIRTY="1",
           PATH=f"{STUBS}:{os.environ.get('PATH', '')}")
for _k in ("ORCH_ROW", "ORCH_KIND", "ORCH_LEASE_PRIORITY_OWNERS"):
    ENV.pop(_k, None)
os.environ["PATH"] = ENV["PATH"]

PLAN = """# PLAN — {id}

## Duties
1. do the thing

## Acceptance
- the thing is done

## Verification
```bash
test -f PROGRESS.md
```
"""


def orch(*args: str, check: bool = False, env: dict | None = None) -> subprocess.CompletedProcess:
    p = subprocess.run([str(ORCH), *args], capture_output=True, text=True, env=env or ENV, cwd=str(WS))
    if check and p.returncode != 0:
        raise AssertionError(f"orch {' '.join(args)} failed:\n{p.stdout}\n{p.stderr}")
    return p


def store():
    from store import Store
    return Store(INST / "state")


def phase(rid: str) -> str:
    return store().phase(rid)


def events(rid: str):
    return list(store().events(rid))


def evnames(rid: str):
    return [e["event"] for e in events(rid)]


def wait(cond, timeout: float = 60, every: float = 0.5, what: str = "") -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(every)
    raise AssertionError(f"timed out waiting for {what or cond}")


def ctl(name: str, text: str = "") -> None:
    (INST / "control" / name).write_text(text)


def plan_dir(lane: str, rid: str) -> Path:
    return WS / f"PHASE_{lane}" / rid


def write_lane(lane: str, rows: list) -> None:
    """rows: (id, gate, extras); every lane is dag."""
    lines = []
    for rid, gate, extras in rows:
        d = plan_dir(lane, rid)
        d.mkdir(parents=True, exist_ok=True)
        if not (d / "PLAN.md").exists():
            (d / "PLAN.md").write_text(PLAN.format(id=rid))
        lines.append(f"{rid}\t-\t{gate}\tmock\tPHASE_{lane}/{rid}/PLAN.md\t{extras}".rstrip())
    (INST / f"queue_{lane}.tsv").write_text("\n".join(lines) + "\n")


def add_rows(lane: str, rows: list) -> None:
    f = INST / f"queue_{lane}.tsv"
    old = f.read_text() if f.exists() else ""
    lines = []
    for rid, gate, extras in rows:
        d = plan_dir(lane, rid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "PLAN.md").write_text(PLAN.format(id=rid))
        lines.append(f"{rid}\t-\t{gate}\tmock\tPHASE_{lane}/{rid}/PLAN.md\t{extras}".rstrip())
    f.write_text(old + "\n".join(lines) + "\n")


def yaml_edit(path: Path, fn) -> None:
    import yaml
    data = yaml.safe_load(path.read_text()) or {}
    fn(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    time.sleep(1.2)   # mtime resolution + one engine tick to reload


def cfg_edit(fn) -> None:
    yaml_edit(INST / "orch.yaml", fn)


def round_edit(tag: str, fn) -> None:
    yaml_edit(INST / "rounds" / tag / "round.yaml", fn)


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(WS), *args], capture_output=True, text=True).stdout


class TwoLane(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmux_isolation.assert_isolated()
        WS.mkdir(parents=True)
        git("init", "-q")
        git("config", "user.email", "t@t")
        git("config", "user.name", "t")
        git("commit", "-q", "--allow-empty", "-m", "init")
        orch("init", str(INST), "--name", "twolane", "--session", SESSION, check=True)
        import yaml
        f = INST / "orch.yaml"
        data = yaml.safe_load(f.read_text())
        data["executors"].update({"default": "mock", "allowed": ["mock", "manual"], "auto_unblock": [],
                                  "flavors": {"mock": "hard"}, "max_unblock_attempts": 0})
        data["scheduler"] = {"mode": "dag", "tick_seconds": 1, "max_parallel": 1, "min_free_mb": 0,
                             "lane_priority": ["Q", "P"]}
        data["review"] = {"policy": "none"}
        data["idle"] = {"nudge_after": 0}
        data["reaper"] = {"closed_grace_secs": 2}
        data["guard"]["resources"] = ["git-lock", {"name": "cpu", "slots": 1}]
        f.write_text(yaml.safe_dump(data, sort_keys=False))
        (INST / "queue_A.tsv").unlink(missing_ok=True)
        # rows that exist before the engine's first tick: one quick, one platform with a HIGHER prio
        write_lane("Q", [("q1", 0, ""), ("ql", 1, "")])
        write_lane("P", [("p1", 0, "prio=9"), ("pl", 1, "")])
        orch("round", "new", "quick", "--lanes", "Q", check=True)
        orch("round", "new", "platform", "--lanes", "P", check=True)

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["tmux", "kill-session", "-t", f"={SESSION}"], capture_output=True)
        if os.environ.get("KEEP") == "1":
            print(f"\nsandbox kept: {SBX}")
        else:
            shutil.rmtree(SBX, ignore_errors=True)

    # -- 01 ------------------------------------------------------------------------------------------------------
    def test_01_quick_lane_dispatches_first(self):
        p = orch("start", "Q", "P")
        self.assertIn("lanes enabled", p.stdout, p.stdout + p.stderr)
        wait(lambda: phase("q1") == "accepted" and phase("p1") == "accepted", 90, what="q1, p1 accepted")
        tq = next(e["epoch"] for e in events("q1") if e["event"] == "dispatch")
        tp = next(e["epoch"] for e in events("p1") if e["event"] == "dispatch")
        self.assertLess(tq, tp, "lane_priority [Q, P] serves the quick lane before a platform row of higher prio")
        cfg_edit(lambda d: d["scheduler"].update(max_parallel=8))

    def test_01b_lane_rank_default_is_todays_sort(self):
        import engine

        class C:
            data = {"scheduler": {}}
        r = engine.lane_rank(C())
        self.assertEqual({r("Q"), r("P"), r("X")}, {0})
        C.data = {"scheduler": {"lane_priority": ["Q", "P"]}}
        r = engine.lane_rank(C())
        self.assertEqual((r("Q"), r("P"), r("X")), (0, 1, 2))

    # -- 02 ------------------------------------------------------------------------------------------------------
    def test_02_quick_row_takes_contended_lease_first(self):
        env = dict(ENV, HOME=str(FAKE_HOME))
        lp = [sys.executable, str(HOME / "lib" / "leases.py")]
        keep = []

        def holder() -> int:
            s = subprocess.Popen(["sleep", "300"])
            keep.append(s)
            return s.pid
        try:
            r = subprocess.run(lp + ["acquire", "HOLDER", "cpu", "--pid", str(holder())], env=env,
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            # the platform row queues first, the quick row a moment later
            pw = subprocess.Popen(lp + ["acquire", "pl", "cpu", "--wait", "--poll", "1", "--pid", str(holder())],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            time.sleep(2.5)
            qw = subprocess.Popen(lp + ["acquire", "ql", "cpu", "--wait", "--poll", "1", "--pid", str(holder())],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            time.sleep(2.5)
            self.assertIsNone(pw.poll())
            self.assertIsNone(qw.poll())
            subprocess.run(lp + ["release", "HOLDER", "cpu"], env=env, capture_output=True)
            qout, _ = qw.communicate(timeout=30)
            self.assertIn("ACQUIRED by ql", qout)
            time.sleep(2.5)
            self.assertIsNone(pw.poll(), "the platform row waits while the quick row holds the slot")
            subprocess.run(lp + ["release", "ql", "cpu"], env=env, capture_output=True)
            pout, _ = pw.communicate(timeout=30)
            self.assertIn("ACQUIRED by pl", pout)
            subprocess.run(lp + ["release", "pl", "cpu"], env=env, capture_output=True)
            waits = (FAKE_HOME / ".local/state/orch/leases/waits.tsv").read_text().splitlines()
            acq = [l.split("\t")[1] for l in waits if l.split("\t")[3] == "acquired"]
            self.assertEqual(acq[-2:], ["ql", "pl"])
        finally:
            for s in keep:
                s.kill()
                s.wait()

    def test_02b_waiter_class_defaults_and_owner_regex(self):
        import leases

        class C:
            data = {"scheduler": {}, "guard": {}}
            instance = INST
        os.environ.pop("ORCH_LEASE_PRIORITY_OWNERS", None)
        self.assertEqual(leases.waiter_class(C(), "SE"), 5, "no built-in owner regex: every waiter is FIFO")
        self.assertEqual(leases.waiter_class(C(), "ql"), 5)
        C.data = {"scheduler": {}, "guard": {"lease_priority_owners": "^MQ"}}
        self.assertEqual(leases.waiter_class(C(), "MQ1"), 1)
        os.environ["ORCH_LEASE_PRIORITY_OWNERS"] = "^CERT"
        try:
            self.assertEqual(leases.waiter_class(C(), "MQ1"), 5, "the environment wins over the config key")
            self.assertEqual(leases.waiter_class(C(), "CERT"), 1)
        finally:
            os.environ.pop("ORCH_LEASE_PRIORITY_OWNERS", None)

    # -- 03 ------------------------------------------------------------------------------------------------------
    def test_03_idle_policy_per_round(self):
        cfg_edit(lambda d: d["idle"].update(nudge_after=2, max_nudges=1, block_after=3))
        round_edit("platform", lambda d: d.update(idle={"block_after": 0}))
        ctl("MOCK_HANG_qi")
        ctl("MOCK_HANG_pi")
        ctl("MOCK_DELAY_qi", "0")
        ctl("MOCK_DELAY_pi", "0")
        add_rows("Q", [("qi", 0, "")])
        add_rows("P", [("pi", 0, "")])
        wait(lambda: phase("qi") == "blocked", 90, what="quick row blocked by the idle budget")
        self.assertIn("idle without a claim", store().status("qi")[1] + json.dumps(store().result("qi")))
        wait(lambda: "idle_nudge" in evnames("pi"), 30, what="platform row nudged")
        time.sleep(6)          # well past the quick lane's block budget
        self.assertEqual(store().status("pi")[0], "NONE", "the platform row is never blocked for silence")
        self.assertTrue(store().dispatch("pi").get("open"))
        self.assertNotIn("halt", evnames("pi"))
        p = orch("round", "status")
        self.assertIn("idle: block_after=0", p.stdout)
        orch("park", "pi", "drill over", check=True)
        cfg_edit(lambda d: d["idle"].update(nudge_after=0))
        import tmuxio
        tmuxio.kill(SESSION, "pi")

    # -- 04 ------------------------------------------------------------------------------------------------------
    def test_04_blocked_policy_per_round(self):
        round_edit("platform", lambda d: d.update(blocked={"action": "park"}))
        ctl("MOCK_pb", "BLOCKED\nneeds a decision the plan does not give\n")
        ctl("MOCK_qb", "BLOCKED\nneeds a decision the plan does not give\n")
        add_rows("P", [("pb", 0, "")])
        add_rows("Q", [("qb", 0, "")])
        wait(lambda: phase("pb") == "parked", 60, what="platform row parked on BLOCKED")
        wait(lambda: phase("qb") == "blocked", 60, what="quick row halted on BLOCKED")
        self.assertIn("blocked_parked", evnames("pb"))
        self.assertNotIn("halt", evnames("pb"))
        self.assertIn("halt", evnames("qb"))
        notes = [json.loads(l) for l in (INST / "state" / "notify.jsonl").read_text().splitlines() if l.strip()]
        pbn = [n for n in notes if "pb" in n.get("title", "")]
        self.assertTrue(pbn and all(n.get("urgency") != "critical" for n in pbn), pbn)
        self.assertTrue(any("qb" in n.get("title", "") and n.get("urgency") == "critical" for n in notes))

    # -- 05 ------------------------------------------------------------------------------------------------------
    def test_05_planned_handover(self):
        round_edit("platform", lambda d: d.update(handover={"max": 1, "state_file": "STATE.md"}))
        ctl("MOCK_DELAY_ph", "0")
        ctl("MOCK_RUN_ph", """d="$ORCH_PLAN_DIR"
if [ -f "$d/STATE.md" ]; then
  echo "resumed at step 2" >> "$d/STATE.md"
  "$ORCH_INSTANCE/orch" handover ph "again"; echo "second rc=$?" >> "$d/STATE.md"
  exit 0
fi
echo "step 1 done" > "$d/STATE.md"
"$ORCH_INSTANCE/orch" handover ph "context is full" || exit 9
sleep 300
""")
        ctl("MOCK_DELAY_qh", "0")
        ctl("MOCK_RUN_qh", """"$ORCH_INSTANCE/orch" handover qh "try"; echo "rc=$?" > "$ORCH_PLAN_DIR/HO.txt"\n""")
        add_rows("P", [("ph", 0, "")])
        add_rows("Q", [("qh", 0, "")])
        wait(lambda: phase("ph") == "accepted", 120, what="ph accepted after a hand-over")
        ev = evnames("ph")
        self.assertIn("handover", ev)
        for bad in ("retier", "halt", "dead", "interrupted"):
            self.assertNotIn(bad, ev)
        self.assertEqual(store().dispatch("ph")["attempt"], 2)
        self.assertEqual([e["attempt"] for e in events("ph") if e["event"] == "dispatch"], [1, 2])
        wo = (INST / "prompts" / "ph.hard.md").read_text()
        self.assertTrue(wo.startswith("<!-- orch:generated"))
        self.assertIn("Continue — read your state file first", wo)
        self.assertIn("PHASE_P/ph/STATE.md", wo)
        self.assertIn("planned hand-over", wo)
        st = (plan_dir("P", "ph") / "STATE.md").read_text()
        self.assertIn("resumed at step 2", st)
        self.assertNotIn("second rc=0", st, "handover.max 1 refuses a second hand-over")
        wait(lambda: phase("qh") == "accepted", 60, what="qh accepted")
        self.assertNotEqual((plan_dir("Q", "qh") / "HO.txt").read_text().strip(), "rc=0",
                            "a lane with hand-over off (handover.max 0) refuses it")
        self.assertEqual(store().dispatch("qh")["attempt"], 1)
        # the operator may not hand over a row with no live session
        p = orch("handover", "qh", "x")
        self.assertNotEqual(p.returncode, 0)

    # -- 06 ------------------------------------------------------------------------------------------------------
    def test_06_interruption_continues_from_state_file(self):
        ctl("MOCK_DELAY_pr", "0")
        ctl("MOCK_RUN_pr", """d="$ORCH_PLAN_DIR"
if [ -f "$d/STATE.md" ]; then echo "resumed" >> "$d/STATE.md"; exit 0; fi
echo "step 1 done" > "$d/STATE.md"
sleep 300
""")
        add_rows("P", [("pr", 0, "")])
        wait(lambda: (plan_dir("P", "pr") / "STATE.md").exists(), 60, what="pr at step 1")
        f = INST / "state" / "pr.dispatch.json"
        d = json.loads(f.read_text())
        d["boot_id"] = "a-boot-before-the-vm-stop"
        f.write_text(json.dumps(d))
        import tmuxio
        tmuxio.kill(SESSION, "pr")
        wait(lambda: phase("pr") == "accepted", 90, what="pr accepted after the interruption")
        ev = evnames("pr")
        self.assertIn("interrupted", ev)
        for bad in ("retier", "halt", "dead"):
            self.assertNotIn(bad, ev)
        wo = (INST / "prompts" / "pr.hard.md").read_text()
        self.assertIn("Continue — read your state file first", wo)
        self.assertIn("an interruption", wo)
        self.assertIn("resumed", (plan_dir("P", "pr") / "STATE.md").read_text())

    # -- 07 ------------------------------------------------------------------------------------------------------
    def test_07_metric_line_keeps_every_accept(self):
        orch("round", "new", "mq", "--lanes", "M", check=True)
        round_edit("mq", lambda d: d.update(goal={"metric_cmd": "sleep 6; echo 1", "name": "n", "direction": "up",
                                                  "target": 5, "instrument": "v1"}))
        for i in (1, 2, 3):
            ctl(f"MOCK_DELAY_m{i}", "0")
        write_lane("M", [("m1", 0, ""), ("m2", 0, ""), ("m3", 0, "")])
        orch("start", "M", check=True)
        wait(lambda: all(phase(f"m{i}") == "accepted" for i in (1, 2, 3)), 90, what="m1..m3 accepted")

        def lines():
            f = INST / "scoreboard.tsv"
            return [l for l in f.read_text().splitlines() if "\tmq\t" in f"\t{l}\t"] if f.exists() else []
        wait(lambda: len(lines()) >= 3, 60, what="three scoreboard lines for series mq")
        self.assertEqual(len(lines()), 3, lines())

    # -- 99 ------------------------------------------------------------------------------------------------------
    def test_99_lint_names_bad_round_keys(self):
        round_edit("quick", lambda d: d.update(idle={"block_after": "soon", "bogus": 1}, blocked={"action": "x"}))
        p = orch("lint")
        out = p.stdout + p.stderr
        self.assertIn("idle.block_after: a whole number", out)
        self.assertIn("idle.bogus: not a per-round key", out)
        self.assertIn("blocked.action: halt or park", out)
        import rounds
        from config_parser import load
        os.environ["ORCH_INSTANCE"] = str(INST)
        cfg = load()
        self.assertEqual(rounds.round_section(cfg, "Q", "idle").get("block_after"),
                         (cfg.data.get("idle") or {}).get("block_after"), "a bad key is ignored, never applied")
        round_edit("quick", lambda d: (d.pop("idle"), d.pop("blocked")))


if __name__ == "__main__":
    unittest.main()
