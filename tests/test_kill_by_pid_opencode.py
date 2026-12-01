#!/usr/bin/env python3
"""bar (b): the real OpenCode TUI, launched with no prompt, is stopped the same way.

Measured on OpenCode 2.4.3 (REPRO.md): the TUI starts `opencode serve --port` (its own session, stdin a socket),
which starts `opencode-pty` (its own session, stdin /dev/null). `tmuxio._detached` reads the latter as a job the row
deliberately detached, so before every path that ends the row left it (and its shells) running. This suite
launches the real TUI through lib/launch.sh with an EMPTY prompt (nothing is submitted, no model is called) and
drives the rig's kill, a window closed from outside, and a lost tmux server.

Fences (an earlier attempt ended other rows' OpenCode sessions):
- opt-in only: ORCH_REAL_OPENCODE=1, else skipped;
- skipped while any OpenCode process on the host carries a launch tag (a live rig row) — run it in a quiet window;
- a private OpenCode: HOME and every XDG_* dir under the test's tmp dir, so no service or state is shared (and no
  credential is present, so no model call is possible);
- before signalling, it asserts the row's processes serve no client outside the row (tmuxio.serving_outside);
- clean-up signals only processes carrying this test's own launch tag AND its own scratch ORCH_INSTANCE.
Everything runs on a private `tmux -L b1042oc<pid>` server with TMUX unset.

    ORCH_REAL_OPENCODE=1 python3 -m unittest tests/test_kill_by_pid_opencode.py -v
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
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

SESSION = "b1042oc"


def find_opencode() -> str:
    for cand in (os.environ.get("ORCH_OPENCODE_BIN"), shutil.which("opencode"),
                 str(Path.home() / ".opencode" / "bin" / "opencode")):
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    return ""


def live_tagged_opencode() -> int:
    """How many OpenCode processes on the host carry ORCH_LAUNCH_TAG (a live rig row). Reads that key's presence only."""
    n = 0
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            comm = Path(f"/proc/{d}/comm").read_text().strip()
            if "opencode" in comm and b"\0ORCH_LAUNCH_TAG=" in b"\0" + Path(f"/proc/{d}/environ").read_bytes():
                n += 1
        except OSError:
            continue
    return n


def wait_for(pred, secs: float = 10.0) -> bool:
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


class KillByPidOpenCode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("ORCH_REAL_OPENCODE") != "1":
            raise unittest.SkipTest("real OpenCode suite is opt-in: ORCH_REAL_OPENCODE=1, in a quiet window")
        cls.bin = find_opencode()
        if not cls.bin:
            raise unittest.SkipTest("no OpenCode binary (set ORCH_OPENCODE_BIN to run this suite)")
        live = live_tagged_opencode()
        if live:
            raise unittest.SkipTest(f"{live} OpenCode process(es) of a live rig row on this host: not run beside them")
        cls.tmp = Path(tempfile.mkdtemp(prefix="b1042oc-"))
        cls.private = {}
        for k, sub in (("HOME", "home"), ("XDG_DATA_HOME", "xdg/data"), ("XDG_STATE_HOME", "xdg/state"),
                       ("XDG_CONFIG_HOME", "xdg/config"), ("XDG_CACHE_HOME", "xdg/cache")):
            (cls.tmp / sub).mkdir(parents=True, exist_ok=True)
            cls.private[k] = str(cls.tmp / sub)
        cls.sock = f"b1042oc{os.getpid()}"
        cls._old_sock = os.environ.get("ORCH_TMUX_SOCKET")
        os.environ["ORCH_TMUX_SOCKET"] = cls.sock
        tmux_isolation.assert_isolated()
        proj = cls.tmp / "proj" / "Docs" / "X"
        proj.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(proj)], check=True)
        cls.inst = proj / "ORCH"
        env = {k: v for k, v in os.environ.items() if k not in ("ORCH_INSTANCE", "ORCH_TMUX_SOCKET")}
        subprocess.run([str(ORCH), "init", str(cls.inst), "--name", "b1042oc", "--session", SESSION],
                       check=True, capture_output=True, env=env)
        # an EMPTY prompt: the TUI starts, no turn is submitted, no model is called
        cls.order = cls.inst / "prompts" / "empty.md"
        cls.order.write_text("\n")
        import yaml
        f = cls.inst / "orch.yaml"
        d = yaml.safe_load(f.read_text())
        d.setdefault("executors", {})["kill_by_pid"] = ["opencode"]
        f.write_text(yaml.safe_dump(d, sort_keys=False))
        tmuxio.ensure_session(SESSION, str(cls.tmp))

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["tmux", "-L", cls.sock, "kill-server"], capture_output=True)
        if cls._old_sock is None:
            os.environ.pop("ORCH_TMUX_SOCKET", None)
        else:
            os.environ["ORCH_TMUX_SOCKET"] = cls._old_sock
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- helpers -------------------------------------------------------------------------------------------
    def setUp(self):
        self._tags: list = []

    def tearDown(self):
        # a failed assertion must not leave a real TUI behind: these are processes this test started.
        for tag in self._tags:
            for pid, start in tmuxio.tagged(tag, keep_detached=True):
                st = tmuxio._stat(pid)
                if st and st[2] == start and self.ours(pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass

    def launch(self, sid: str) -> dict:
        """Start the real TUI through lib/launch.sh with an empty prompt; wait for its own-session helper."""
        env = {"ORCH_INSTANCE": str(self.inst), "ORCH_ROW": sid, "ORCH_KIND": "row", "ORCH_PLAN_DIR": "",
               "ORCH_BIN_OPENCODE": self.bin, "ORCH_OPENCODE_FLAGS": "--auto", "ORCH_EXTRA_ARGS": "", **self.private}
        envs = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
        cmd = (f"{envs} {shlex.quote(str(LIB / 'launch.sh'))} {sid} opencode "
               f"{shlex.quote(str(self.order))}")
        ident = tmuxio.new_window(SESSION, sid, str(self.tmp), cmd)
        self.assertIsNotNone(ident, "the OpenCode row did not start")
        state = self.inst / "state"
        rec = {}
        self.assertTrue(wait_for(lambda: (rec.update(self._record(sid)) or rec.get("kill")), 20),
                        "lib/launch.sh wrote no kill-by-pid record")
        self.assertTrue(rec.get("kill"), "a listed executor's record must ask for a kill by pid")
        tag = rec["tag"]
        self._tags.append(tag)
        self.assertTrue(wait_for(lambda: self.helper(tag) is not None, 30),
                        "the OpenCode TUI started no own-session helper")
        return {"sid": sid, "tag": tag, "state": state}

    def _record(self, sid: str) -> dict:
        try:
            return json.loads((self.inst / "state" / f"{sid}.launch").read_text())
        except (OSError, ValueError):
            return {}

    def cmdline(self, pid: int) -> str:
        try:
            return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            return ""

    def ours(self, pid: int) -> bool:
        """The process belongs to this test's scratch instance (its ORCH_INSTANCE is under the test's tmp dir)."""
        try:
            raw = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            return False
        return f"\0ORCH_INSTANCE={self.inst}".encode() in b"\0" + raw

    def helper(self, tag: str):
        """The survivor shape: a process of this row that leads its own session with stdin /dev/null
        (OpenCode 2.4.3's `opencode-pty`), which `_detached` skipped before case."""
        for pid, _ in tmuxio.tagged(tag, keep_detached=True):
            st = tmuxio._stat(pid)
            try:
                devnull = os.readlink(f"/proc/{pid}/fd/0") == "/dev/null"
            except OSError:
                devnull = False
            if st and st[1] == pid and devnull and self.ours(pid):
                return pid
        return None

    def assert_unshared(self, tag: str):
        procs = tmuxio.tagged(tag, keep_detached=True)
        self.assertTrue(procs and all(self.ours(p) for p, _ in procs), "a tagged process is not this test's own")
        self.assertEqual(tmuxio.serving_outside(procs), [], "the row's OpenCode serves a client outside the row")

    def survivors(self, tag: str):
        return [pid for pid, _ in tmuxio.tagged(tag, keep_detached=True)]

    def gone(self, tag: str, secs: float = 7.0) -> bool:
        return wait_for(lambda: not self.survivors(tag), secs)

    def no_window(self, sid: str) -> bool:
        return sid not in tmuxio.windows(SESSION)

    # -- the bar -------------------------------------------------------------------------------------------
    def test_rig_kill_ends_the_real_helper_and_leaves_no_window(self):
        row = self.launch("ocreap")
        pid = self.helper(row["tag"])
        self.assertIsNotNone(pid, "no own-session helper (stdin /dev/null) was found")
        self.assert_unshared(row["tag"])
        self.assertTrue(tmuxio.kill(SESSION, row["sid"], grace=3.0, state=row["state"]))
        self.assertTrue(self.gone(row["tag"], secs=5.0), "the real OpenCode helper outlived the rig's kill")
        self.assertTrue(self.no_window(row["sid"]), "an empty window was left behind")

    def test_external_kill_window_ends_the_real_helper(self):
        row = self.launch("ocexternal")
        pid = self.helper(row["tag"])
        self.assertIsNotNone(pid, "no own-session helper (stdin /dev/null) was found")
        self.assert_unshared(row["tag"])
        self.assertEqual(tmuxio._run(["kill-window", "-t", f"={SESSION}:={row['sid']}"]).returncode, 0)
        self.assertTrue(self.gone(row["tag"], secs=7.0),
                        "a window closed from outside left the real OpenCode helper running")

    def test_lost_tmux_server_ends_the_real_helper(self):
        row = self.launch("oclost")
        pid = self.helper(row["tag"])
        self.assertIsNotNone(pid, "no own-session helper (stdin /dev/null) was found")
        self.assert_unshared(row["tag"])
        subprocess.run(["tmux", "-L", self.sock, "kill-server"], capture_output=True)
        self.assertTrue(self.gone(row["tag"], secs=7.0), "a lost tmux server left the real OpenCode helper running")
        time.sleep(0.5)
        tmuxio.ensure_session(SESSION, str(self.tmp))      # the rest of the class keeps a server

    def test_an_opencode_shaped_process_with_a_different_tag_survives(self):
        row = self.launch("ocbystander")
        self.assert_unshared(row["tag"])
        other_tag = "b1042oc.other"
        other = subprocess.Popen(["sleep", "300"], start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL,
                                 env={**os.environ, "ORCH_LAUNCH_TAG": other_tag})
        self.addCleanup(other.kill)
        self.assertTrue(tmuxio.kill(SESSION, row["sid"], grace=3.0, state=row["state"]))
        self.assertTrue(self.gone(row["tag"], secs=5.0), "the listed row's real helper survived")
        time.sleep(1)
        self.assertIsNone(other.poll(), "a process with another launch tag was signalled")


if __name__ == "__main__":
    unittest.main()
