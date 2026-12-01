#!/usr/bin/env python3
"""an OpenCode-shaped row the rig stops is stopped.

`executors.kill_by_pid` lists the executors whose adapters start helpers in their own session (OpenCode's
`serve` helper leads its own session with stdin /dev/null, which `tmuxio._detached` reads as a job the row
detached). Listed, lib/launch.sh records the window's processes and every path that ends the row signals
them by pid; unlisted executors keep today's path.

The row is the framework's mock adapter with a MOCK_RUN script that starts the same shape as OpenCode:
a HUP-deaf TUI, a helper in its own session with stdin /dev/null, and (in one test) a real `orch longrun`
job. Everything runs on a private `tmux -L b1042t<pid>` server with TMUX unset, no model, no network.

    python3 -m unittest tests/test_kill_by_pid.py -v
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIB = HERE.parent / "lib"
ORCH = HERE.parent / "bin" / "orch"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(LIB))
import tmux_isolation  # noqa: E402,F401
import tmuxio  # noqa: E402

SESSION = "b1042eng"


def wait_for(pred, secs: float = 10.0) -> bool:
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


class KillByPid(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="case-"))
        cls.sock = f"b1042t{os.getpid()}"
        cls._old_sock = os.environ.get("ORCH_TMUX_SOCKET")
        os.environ["ORCH_TMUX_SOCKET"] = cls.sock
        tmux_isolation.assert_isolated()
        proj = cls.tmp / "proj" / "Docs" / "X"
        proj.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(proj)], check=True)
        cls.inst = proj / "ORCH"
        env = {k: v for k, v in os.environ.items() if k not in ("ORCH_INSTANCE", "ORCH_TMUX_SOCKET")}
        subprocess.run([str(ORCH), "init", str(cls.inst), "--name", "case", "--session", SESSION],
                       check=True, capture_output=True, env=env)
        (cls.inst / "prompts" / "stub.md").write_text("stub work order\n")
        cls.idents: dict = {}
        # one row in the queue, for the paths that end an unblock/review session or a hand-over
        for rid in ("r1", "r2"):
            (cls.inst.parent / "PA" / rid).mkdir(parents=True, exist_ok=True)
            (cls.inst.parent / "PA" / rid / "PLAN.md").write_text(f"# {rid} plan\n")
        (cls.inst / "queue_A.tsv").write_text("".join(f"{r}\t-\t0\tmock\tPA/{r}/PLAN.md\n"
                                                      for r in ("r1", "r2")))
        cls.switch(["mock"])

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["tmux", "-L", cls.sock, "kill-server"], capture_output=True)
        if cls._old_sock is None:
            os.environ.pop("ORCH_TMUX_SOCKET", None)
        else:
            os.environ["ORCH_TMUX_SOCKET"] = cls._old_sock
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- helpers -------------------------------------------------------------------------------------------
    @classmethod
    def switch(cls, names):
        import yaml
        f = cls.inst / "orch.yaml"
        d = yaml.safe_load(f.read_text())
        d.setdefault("executors", {})["kill_by_pid"] = names
        f.write_text(yaml.safe_dump(d, sort_keys=False))

    def launch(self, sid: str, body: str) -> Path:
        """Launch sid the engine's way through lib/launch.sh and the mock adapter; -> its scratch dir."""
        d = self.tmp / sid
        d.mkdir(exist_ok=True)
        (self.inst / "control" / f"MOCK_DELAY_{sid}").write_text("0\n")
        (self.inst / "control" / f"MOCK_RUN_{sid}").write_text(body)
        env = {"ORCH_INSTANCE": str(self.inst), "ORCH_ROW": sid, "ORCH_KIND": "row", "ORCH_PLAN_DIR": ""}
        envs = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
        cmd = (f"{envs} {shlex.quote(str(LIB / 'launch.sh'))} {sid} mock "
               f"{shlex.quote(str(self.inst / 'prompts' / 'stub.md'))}")
        tmuxio.ensure_session(SESSION, str(self.tmp))
        ident = tmuxio.new_window(SESSION, sid, str(self.tmp), cmd)
        self.assertIsNotNone(ident, "the stub row did not start")
        self.idents[sid] = ident
        return d

    # -- engine-path helpers -------------------------------------------------------------------------------
    def engine(self):
        import config_parser
        from engine import Engine
        return Engine(config_parser.load(str(self.inst)))

    def cfg_set(self, **sections):
        """Merge sections into the sandbox orch.yaml (the engine paths need a grace, a cap or a switch)."""
        import yaml
        f = self.inst / "orch.yaml"
        d = yaml.safe_load(f.read_text())
        for k, v in sections.items():
            d.setdefault(k, {}).update(v)
        f.write_text(yaml.safe_dump(d, sort_keys=False))

    def record(self, eng, sid: str, **kw):
        d = {"sid": sid, "kind": "row", "executor": "mock", "lane": "A", "open": True,
             "epoch": int(time.time()), "attempt": 1, "boot_id": tmuxio.boot_id(),
             "tmux_created": tmuxio.session_created(SESSION), "ident": self.idents[sid]}
        d.update(kw)
        eng.st.write_dispatch(sid, d)
        return d

    def dead_row(self, sid: str):
        """Launch a stub row that ends by itself (the session exits, its helper does not): -> (dir, pids)."""
        d = self.launch(sid, self.row_body(self.tmp / sid, keep=False))
        p = self.wait_pids(d)
        self.assertTrue(wait_for(lambda: (w := tmuxio.windows(SESSION).get(sid)) is None or not w["alive"], 15),
                        "the stub row's window did not die by itself")
        return d, p

    def pids(self, d: Path) -> dict:
        out = {}
        for k in ("tui", "helper", "job"):
            f = d / f"{k}.pid"
            if f.is_file() and f.read_text().strip():
                out[k] = int(f.read_text().strip())
        return out

    def wait_pids(self, d: Path, keys=("tui", "helper"), secs=10.0) -> dict:
        got = {}
        wait_for(lambda: (got.update(self.pids(d)) or set(keys) <= set(got)), secs)
        self.assertTrue(set(keys) <= set(got), f"the stub row did not write {keys}: {got}")
        return got

    def alive(self, pid: int) -> bool:
        return tmuxio._stat(pid) is not None

    def gone(self, pid: int, secs: float = 5.0) -> bool:
        return wait_for(lambda: not self.alive(pid), secs)

    def no_window(self, sid: str) -> bool:
        return sid not in tmuxio.windows(SESSION)

    def row_body(self, d: Path, longrun: bool = False, keep: bool = True) -> str:
        lines = [
            "trap '' HUP",
            # the helper OpenCode's `serve` starts: own session, stdin /dev/null, tag inherited
            f"setsid nohup bash -c 'echo $$ > {d}/helper.pid; trap \"\" HUP; exec sleep 300' "
            f"> /dev/null 2>&1 < /dev/null &",
            # a HUP-deaf TUI that keeps the adapter busy (the mock runs this script in the foreground)
            f"echo $$ > {d}/tui.pid",
        ]
        if longrun:
            lines.append(f'{shlex.quote(str(self.inst / "orch"))} longrun {d}/job.log -- sleep 300 '
                         f'> {d}/longrun.out 2>&1')
        if keep:
            lines.append("while :; do sleep 60; done")
        return "\n".join(lines) + "\n"

    # -- the bar -------------------------------------------------------------------------------------------
    def test_kill_by_pid_ends_the_own_session_helper_and_leaves_no_window(self):
        sid = "listedkill"
        d = self.launch(sid, self.row_body(self.tmp / sid))
        p = self.wait_pids(d)
        rec = json.loads((self.inst / "state" / f"{sid}.launch").read_text())
        self.assertTrue(rec["kill"], "a listed executor's launch record must ask for a kill by pid")
        self.assertTrue(tmuxio.kill(SESSION, sid, grace=1.0, state=self.inst / "state"))
        self.assertTrue(self.gone(p["helper"]), "the own-session helper outlived the rig's kill")
        self.assertTrue(self.gone(p["tui"]), "the session process outlived the rig's kill")
        self.assertTrue(self.no_window(sid), "an empty window was left behind")

    def test_external_kill_window_still_ends_the_helper(self):
        sid = "externalkill"
        d = self.launch(sid, self.row_body(self.tmp / sid))
        p = self.wait_pids(d)
        self.assertEqual(tmuxio._run(["kill-window", "-t", f"={SESSION}:={sid}"]).returncode, 0)
        self.assertTrue(self.gone(p["helper"]), "a window closed from outside left the helper running")

    def test_lost_tmux_server_still_ends_the_helper(self):
        sid = "lostserver"
        d = self.launch(sid, self.row_body(self.tmp / sid))
        p = self.wait_pids(d)
        subprocess.run(["tmux", "-L", self.sock, "kill-server"], capture_output=True)
        self.assertTrue(self.gone(p["helper"]), "a lost tmux server left the helper running")
        time.sleep(0.5)
        tmuxio.ensure_session(SESSION, str(self.tmp))      # the rest of the class keeps a server

    def test_unlisted_executor_keeps_todays_path(self):
        sid = "unlisted"
        self.switch([])
        try:
            d = self.launch(sid, self.row_body(self.tmp / sid))
            p = self.wait_pids(d)
            rec = json.loads((self.inst / "state" / f"{sid}.launch").read_text())
            self.assertFalse(rec["kill"], "an unlisted executor must record kill=false")
            self.assertTrue(tmuxio.kill(SESSION, sid, grace=1.0, state=self.inst / "state"))
            time.sleep(2)
            self.assertTrue(self.alive(p["helper"]),
                            "an unlisted executor's own-session helper must keep today's path")
            os.kill(p["helper"], 9)                        # this test started it
        finally:
            self.switch(["mock"])

    def test_a_listed_rows_longrun_job_survives(self):
        sid = "longrun"
        d = self.launch(sid, self.row_body(self.tmp / sid, longrun=True))
        p = self.wait_pids(d, keys=("tui", "helper", "job"), secs=15)
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(p["job"])], capture_output=True))
        self.assertTrue(tmuxio.kill(SESSION, sid, grace=1.0, state=self.inst / "state"))
        self.assertTrue(self.gone(p["helper"]))
        time.sleep(1)
        self.assertTrue(self.alive(p["job"]), "an `orch longrun` job was killed with the row")

    def test_a_recorded_pid_with_a_different_start_time_is_never_signalled(self):
        sid = "reused"
        victim = subprocess.Popen(["sleep", "60"])
        self.addCleanup(victim.kill)
        (self.inst / "state" / f"{sid}.launch").write_text(json.dumps(
            {"boot": tmuxio.boot_id(), "tag": "no-such-tag", "kill": True,
             "pids": [[victim.pid, "0"]]}) + "\n")
        tmuxio.ensure_session(SESSION, str(self.tmp))
        self.assertTrue(tmuxio.new_window(SESSION, sid, str(self.tmp), "sleep 60"))
        tmuxio.kill(SESSION, sid, grace=0.5, state=self.inst / "state")
        time.sleep(1)
        self.assertTrue(self.alive(victim.pid), "a reused pid (different start time) was signalled")


    # -- bar (a): every end path REPRO.md names, through the framework's own code -----------------------------
    def test_path_reaper(self):
        sid = "pathreap"
        d = self.launch(sid, self.row_body(self.tmp / sid))
        p = self.wait_pids(d)
        self.cfg_set(reaper={"enabled": True, "closed_grace_secs": 0})
        eng = self.engine()
        eng.st.write_result(sid, {"phase": "accepted"})
        self.record(eng, sid, open=False, ended_epoch=int(time.time()) - 100)
        eng.reap()
        self.assertTrue(self.gone(p["helper"]), "the reaper left the own-session helper running")
        self.assertTrue(self.no_window(sid), "the reaper left the row's window behind")

    def test_path_park(self):
        sid = "pathpark"
        d = self.launch(sid, self.row_body(self.tmp / sid))
        p = self.wait_pids(d)
        eng = self.engine()
        self.record(eng, sid)
        import steward
        self.assertTrue(steward.park(eng, sid, "parked for the lane lead", by="test"))
        self.assertTrue(self.gone(p["helper"]), "a park left the own-session helper running")
        self.assertTrue(self.no_window(sid), "a park left the row's window behind")

    def test_path_reset(self):
        rid, sub = "r2", "ub-r2-1"
        d = self.launch(rid, self.row_body(self.tmp / rid))
        p = self.wait_pids(d)
        d2 = self.launch(sub, self.row_body(self.tmp / sub))
        p2 = self.wait_pids(d2)
        eng = self.engine()
        self.record(eng, rid)
        self.record(eng, sub, kind="unblock")
        import orchctl
        orchctl.reset(eng, rid)
        self.assertTrue(self.gone(p["helper"]), "reset left the row's own helper running")
        self.assertTrue(self.gone(p2["helper"]), "reset left the old attempt's unblock helper running")
        self.assertTrue(self.no_window(rid) and self.no_window(sub), "reset left a window behind")

    def test_path_idle_block(self):
        sid = "pathidle"
        d = self.launch(sid, self.row_body(self.tmp / sid))
        p = self.wait_pids(d)
        eng = self.engine()
        self.record(eng, sid)
        eng.st.write_int(f"{sid}.idle_nudges", 1)
        eng.st.write_int(f"{sid}.idle_last", 0)
        eng.idle_nudge(sid, "row", eng.st.dispatch(sid), {}, 9999, 1, 1)
        self.assertTrue(self.gone(p["helper"]), "the idle block left the own-session helper running")
        self.assertTrue(self.no_window(sid), "the idle block left the row's window behind")

    def test_path_handover(self):
        sid = "r1"
        d = self.launch(sid, self.row_body(self.tmp / sid))
        p = self.wait_pids(d)
        self.cfg_set(handover={"max": 1})
        eng = self.engine()
        self.record(eng, sid)
        import handover
        (self.inst / "state" / f"{sid}.handover.request").write_text(json.dumps(
            {"row": sid, "by": "test", "reason": "a long row moves to a fresh session",
             "attempt": 1, "epoch": int(time.time())}) + "\n")
        self.assertTrue(handover.handle(eng, sid))
        self.assertTrue(self.gone(p["helper"]), "hand-over left the old session's helper running")
        self.assertTrue(self.no_window(sid), "hand-over left the old session's window behind")

    def test_path_stop_timeout_block(self):
        sid = "pathstop"
        d = self.launch(sid, self.row_body(self.tmp / sid))
        p = self.wait_pids(d)
        self.cfg_set(scheduler={"timeout_action": "block"})
        eng = self.engine()
        self.record(eng, sid)
        eng.on_timeout(sid, eng.st.dispatch(sid), 1)
        self.assertTrue(self.gone(p["helper"]), "a time-budget stop left the own-session helper running")
        self.assertTrue(self.no_window(sid), "a time-budget stop left the row's window behind")

    def test_path_halt(self):
        sid = "pathhalt"
        d, p = self.dead_row(sid)
        eng = self.engine()
        self.record(eng, sid, open=False, ended_epoch=int(time.time()) - 100)
        eng.halt(sid, None, "halted", "test halt")
        eng.reap()
        self.assertTrue(self.gone(p["helper"]), "a halted row's own-session helper survived the reaper")
        self.assertTrue(self.no_window(sid), "a halted row's dead window was left behind")

    def test_a_process_the_rig_did_not_launch_survives_every_path(self):
        sid = "bystander"
        d = self.launch(sid, self.row_body(self.tmp / sid))
        p = self.wait_pids(d)
        other = subprocess.Popen(["sleep", "300"], start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(other.kill)
        self.assertTrue(tmuxio.kill(SESSION, sid, grace=1.0, state=self.inst / "state"))
        self.assertTrue(self.gone(p["helper"]), "the listed row's own-session helper survived")
        time.sleep(1)
        self.assertIsNone(other.poll(), "a process the rig did not launch was signalled")


    def test_a_helper_another_session_uses_is_spared(self):
        """A shared helper (it serves a client outside the row: OpenCode's per-user `serve --service`, had a row
        started it) is never ended with the row: ending it would end the other session's client. The row's own
        helper still ends."""
        sid = "shared"
        d = self.tmp / sid
        d.mkdir(exist_ok=True)
        sock = d / "s.sock"
        server = ("import os,socket,sys,time; s=socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.listen(4); "
                  "open(sys.argv[2],'w').write(str(os.getpid())); c=[]\n"
                  "while True: c.append(s.accept()[0])")
        body = self.row_body(d, keep=False) + (
            f"setsid nohup python3 -c {shlex.quote(server)} {sock} {d}/shared.pid > /dev/null 2>&1 < /dev/null &\n"
            "while :; do sleep 60; done\n")
        self.launch(sid, body)
        p = self.wait_pids(d)
        self.assertTrue(wait_for(lambda: (d / "shared.pid").is_file() and (d / "shared.pid").read_text(), 10))
        shared = int((d / "shared.pid").read_text())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(shared)], capture_output=True))
        client = subprocess.Popen([sys.executable, "-c", "import socket,sys,time; c=socket.socket(socket.AF_UNIX); "
                                   "c.connect(sys.argv[1]); time.sleep(300)", str(sock)],
                                  start_new_session=True, stdin=subprocess.DEVNULL)
        self.addCleanup(client.kill)
        time.sleep(0.5)
        self.assertTrue(tmuxio.kill(SESSION, sid, grace=1.0, state=self.inst / "state"))
        self.assertTrue(self.gone(p["helper"]), "the row's own helper survived")
        self.assertTrue(self.gone(p["tui"]), "the row's session process survived")
        self.assertTrue(self.no_window(sid), "an empty window was left behind")
        time.sleep(1.5)
        self.assertTrue(self.alive(shared), "a helper serving a client outside the row was ended with the row")
        self.assertIsNone(client.poll(), "the other session's client was ended")

if __name__ == "__main__":
    unittest.main()
