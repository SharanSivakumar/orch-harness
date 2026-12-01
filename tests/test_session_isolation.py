#!/usr/bin/env python3
"""a launched session cannot reach the rig's tmux server through an inherited $TMUX, and carries no paging
variable; a rig names its own server once (project.tmux_socket) and every framework call reaches it.

Everything runs on private servers (tests/tmux_isolation.py first: private TMUX_TMPDIR, no TMUX).

    python3 -m unittest tests/test_session_isolation.py -v
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
LIB = HERE.parent / "lib"
ORCH = HERE.parent / "bin" / "orch"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(LIB))
import tmux_isolation  # noqa: E402,F401
import tmuxio  # noqa: E402

PAGING = {"STATUS_BOT_TOKEN": "stub", "STATUS_BOT_ALLOWED_USER": "stub", "TELEGRAM_BOT_TOKEN": "stub",
          "TELEGRAM_HOME_CHANNEL": "stub", "STATUS_BOT_THREAD_ID": "stub", "OTHER_THREAD_ID": "stub"}
STRIPPED = ("TMUX", "TMUX_PANE", *PAGING)


def wait_for(path: Path, secs: float = 30) -> bool:
    end = time.time() + secs
    while time.time() < end:
        if path.exists() and path.stat().st_size:
            return True
        time.sleep(0.1)
    return False


class SessionIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmux_isolation.assert_isolated()
        cls.tmp = Path(tempfile.mkdtemp(prefix="case-"))
        cls.sock = f"b1041rig{os.getpid()}"
        proj = cls.tmp / "proj" / "Docs" / "X"
        proj.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(proj)], check=True)
        cls.inst = proj / "ORCH"
        env = {k: v for k, v in os.environ.items() if k not in ("ORCH_INSTANCE", "ORCH_TMUX_SOCKET")}
        subprocess.run([str(ORCH), "init", str(cls.inst), "--name", "case", "--session", "b1041eng"],
                       check=True, capture_output=True, env=env)
        import yaml
        f = cls.inst / "orch.yaml"
        d = yaml.safe_load(f.read_text())
        d["project"]["tmux_socket"] = cls.sock
        f.write_text(yaml.safe_dump(d, sort_keys=False))
        (cls.inst / "prompts" / "stub.md").write_text("stub order\n")

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["tmux", "-L", cls.sock, "kill-server"], capture_output=True)

    def env(self, **kw):
        e = {k: v for k, v in os.environ.items() if k not in ("ORCH_INSTANCE", "ORCH_TMUX_SOCKET")}
        e.update(kw)
        return e

    def test_config_names_the_server_and_the_caller_may_override_it(self):
        sh = subprocess.run([sys.executable, str(LIB / "config_parser.py"), "--sh"], capture_output=True, text=True,
                            env=self.env(ORCH_INSTANCE=str(self.inst)), check=True).stdout
        self.assertIn(f"ORCH_TMUX_SOCKET={self.sock}", sh)
        self.assertIn("ORCH_SESSION_ENV_STRIP=", sh)
        sh = subprocess.run([sys.executable, str(LIB / "config_parser.py"), "--sh"], capture_output=True, text=True,
                            env=self.env(ORCH_INSTANCE=str(self.inst), ORCH_TMUX_SOCKET="mine"), check=True).stdout
        self.assertIn("ORCH_TMUX_SOCKET=mine", sh)

    def test_tmuxio_reaches_the_instance_server_from_orch_yaml_alone(self):
        tmuxio._INSTANCE_SOCKET.clear()
        with mock.patch.dict(os.environ, {"ORCH_INSTANCE": str(self.inst)}):
            os.environ.pop("ORCH_TMUX_SOCKET", None)
            self.assertEqual(tmuxio.socket_args(), ["-L", self.sock])
            self.assertEqual(tmuxio.cli(), f"tmux -L {self.sock}")
            with mock.patch.dict(os.environ, {"ORCH_TMUX_SOCKET": "mine"}):
                self.assertEqual(tmuxio.socket_args(), ["-L", "mine"], "the caller's own server wins")
        tmuxio._INSTANCE_SOCKET.clear()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ORCH_INSTANCE", None)
            os.environ.pop("ORCH_TMUX_SOCKET", None)
            self.assertEqual(tmuxio.socket_args(), [], "no instance, no socket: the default server, unchanged")

    def launch(self, sid: str, kind: str, script: str) -> Path:
        """Dispatch a mock session the engine's way, on a server started with paging variables in its environment."""
        out = self.tmp / f"{sid}.out"
        (self.inst / "control" / f"MOCK_DELAY_{sid}").write_text("0\n")
        (self.inst / "control" / f"MOCK_RUN_{sid}").write_text(script.replace("@OUT@", str(out)) + "\n")
        code = (
            "import sys, shlex; sys.path.insert(0, sys.argv[1]); import tmuxio\n"
            "lib, sid, kind, inst, root = sys.argv[1:]\n"
            "tmuxio.ensure_session('b1041eng', root)\n"
            "tmuxio.new_window('b1041eng', 'standin', root, 'sleep 600')\n"
            "env = {'ORCH_INSTANCE': inst, 'ORCH_ROW': sid, 'ORCH_KIND': kind, 'ORCH_PLAN_DIR': ''}\n"
            "cmd = ' '.join(f'{k}={shlex.quote(v)}' for k, v in env.items())\n"
            "cmd += f\" {shlex.quote(lib + '/launch.sh')} {sid} mock {shlex.quote(inst + '/prompts/stub.md')}\"\n"
            "print(tmuxio.new_window('b1041eng', sid, root, cmd))\n")
        subprocess.run([sys.executable, "-c", code, str(LIB), sid, kind, str(self.inst), str(self.tmp)], check=True,
                       env=self.env(ORCH_INSTANCE=str(self.inst), **PAGING), capture_output=True)
        return out

    def test_a_launched_session_has_no_tmux_or_paging_variable(self):
        for kind in ("row", "review", "unblock"):
            out = self.launch(f"env{kind}", kind, "env > @OUT@")
            self.assertTrue(wait_for(out), kind)
            names = {ln.split("=", 1)[0] for ln in out.read_text().splitlines() if "=" in ln}
            self.assertFalse(names & set(STRIPPED), f"{kind}: {sorted(names & set(STRIPPED))}")
            self.assertIn("ORCH_TMUX_SOCKET", names, "the session still names the rig's server for orch's own calls")
        glob = subprocess.run(["tmux", "-L", self.sock, "show-environment", "-g", "STATUS_BOT_TOKEN"],
                              capture_output=True, text=True)
        self.assertEqual(glob.returncode, 0, "the server itself carries the variable (the test is not vacuous)")

    def test_a_bare_kill_server_from_a_session_leaves_the_rig_alive(self):
        out = self.launch("killer", "row", "tmux kill-server > /dev/null 2>&1; echo rc=$? > @OUT@")
        self.assertTrue(wait_for(out))
        time.sleep(0.5)
        wins = subprocess.run(["tmux", "-L", self.sock, "list-windows", "-t", "=b1041eng", "-F", "#{window_name}"],
                              capture_output=True, text=True).stdout.split()
        self.assertIn("standin", wins, f"the rig server lost its windows: {wins}")

    def test_the_closing_line_is_still_read_from_inside_a_stripped_session(self):
        (self.inst / "control" / "MOCK_PANE_sealer").write_text("ORCH_CLOSE sealer CLOSED — stub\n")  # printed in the pane
        out = self.launch("sealer", "row", "sleep 0.5; . \"$ORCH_LIB/closing.sh\"; closing_line sealer > @OUT@")
        self.assertTrue(wait_for(out))
        self.assertIn("ORCH_CLOSE sealer CLOSED", out.read_text())

    def test_session_env_wrapper_strips_and_execs(self):
        e = self.env(TMUX="/x/y,1,0", TMUX_PANE="%1", KEEP_ME="1", **PAGING)
        e.pop("ORCH_SESSION_ENV_STRIP", None)
        p = subprocess.run([str(LIB / "session_env.sh"), "--", "env"], capture_output=True, text=True, env=e, check=True)
        names = {ln.split("=", 1)[0] for ln in p.stdout.splitlines() if "=" in ln}
        self.assertFalse(names & set(STRIPPED), sorted(names & set(STRIPPED)))
        self.assertIn("KEEP_ME", names)
        e["ORCH_SESSION_ENV_STRIP"] = "KEEP_*"
        p = subprocess.run([str(LIB / "session_env.sh"), "--", "env"], capture_output=True, text=True, env=e, check=True)
        names = {ln.split("=", 1)[0] for ln in p.stdout.splitlines() if "=" in ln}
        self.assertNotIn("KEEP_ME", names, "the configured list is honoured")
        self.assertNotIn("TMUX", names, "TMUX is always stripped, whatever the list")


if __name__ == "__main__":
    unittest.main()
