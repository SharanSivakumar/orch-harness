"""orch mail: the selftest, plus the doorbell typed into a pane on a private tmux server."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "lib"
MAIL = [sys.executable, str(LIB / "mail.py")]


class MailTest(unittest.TestCase):
    def test_selftest(self):
        r = subprocess.run(MAIL + ["selftest"], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SELFTEST PASS", r.stdout)

    def test_ring_types_one_line_doorbell_never_the_text(self):
        d = tempfile.mkdtemp()
        sock = f"orchmail{os.getpid()}"
        env = dict(os.environ, ORCH_MAIL_DIR=d, ORCH_TMUX_SOCKET=sock)
        env.pop("TMUX", None)
        subprocess.run(["tmux", "-L", sock, "new-session", "-d", "-s", "drv", "-n", "main", "cat"], env=env, check=True)
        try:
            subprocess.run(MAIL + ["register", "driver", "drv:main"], env=env, check=True, capture_output=True)
            r = subprocess.run(MAIL + ["send", "driver", "--ring", "SECRET-DETAIL lives in the ref"], env=env,
                               capture_output=True, text=True)
            self.assertIn("ring=rung", r.stdout)
            time.sleep(0.5)
            pane = subprocess.run(["tmux", "-L", sock, "capture-pane", "-p", "-t", "drv:main"], env=env,
                                  capture_output=True, text=True).stdout
            self.assertIn("mail: 1 new for driver", pane)
            self.assertNotIn("SECRET-DETAIL", pane)
        finally:
            subprocess.run(["tmux", "-L", sock, "kill-server"], env=env, capture_output=True)


if __name__ == "__main__":
    unittest.main()
