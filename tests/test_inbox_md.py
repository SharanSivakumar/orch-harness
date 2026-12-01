#!/usr/bin/env python3
"""steward/INBOX.md marks closed items: `## <k>. [DONE <date> · <letter>] <title>`.

Throwaway instance, no engine, no model, no network: items are planted through lib/steward.py's own add/close
functions and the human view is read back.

    python3 -m unittest tests/test_inbox_md.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

HOME = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HOME / "lib"))
import steward  # noqa: E402


class _St:
    def event(self, *a, **k):
        pass

    def engine_log(self, *a, **k):
        pass


class InboxMd(unittest.TestCase):
    def setUp(self):
        self.sbx = Path(tempfile.mkdtemp(prefix="orch-inboxmd-"))
        (self.sbx / "state").mkdir()
        self.cfg = SimpleNamespace(instance=self.sbx, state=self.sbx / "state", data={})
        self.rig = SimpleNamespace(cfg=self.cfg, st=_St())
        self.md = self.sbx / "steward" / "INBOX.md"

    def tearDown(self):
        if not os.environ.get("KEEP"):
            shutil.rmtree(self.sbx, ignore_errors=True)

    def heads(self):
        return [ln for ln in self.md.read_text().splitlines() if ln.startswith("## ")]

    def test_done_marks_heading_keeps_body_and_open_items(self):
        k1 = steward.add_inbox(self.rig, 1, "first question", "A) yes B) no\nbody one", row="r1")
        k2 = steward.add_inbox(self.rig, 2, "second question", "A) yes B) no\nbody two", row="r2")
        steward.mark_inbox_done(self.cfg, k1, letter="b", note="why")
        h = self.heads()
        self.assertRegex(h[0], r"^## 1\. \[DONE \d{4}-\d\d-\d\d \d\d:\d\d · B\] first question$")
        self.assertEqual(h[1], "## 2. second question", "an open item is not marked")
        self.assertIn("body one", self.md.read_text(), "the body stays as written")
        self.assertEqual([i["k"] for i in steward.inbox_items(self.cfg)], [k2], "inbox.jsonl stays the record")
        # idempotent: a second close or sync never marks twice
        steward.mark_inbox_done(self.cfg, k1, letter="b")
        self.assertEqual(steward.sync_inbox_md(self.cfg), 0)
        self.assertEqual(self.md.read_text().count("[DONE"), 1)

    def test_sync_backfills_items_closed_before_the_mark_existed(self):
        for n in (1, 2, 3):
            steward.add_inbox(self.rig, n, f"q{n}", "A) x B) y")
        # closed the old way: a record only, the view untouched
        with open(self.cfg.state / "steward" / "inbox.jsonl", "a") as f:
            for k in (1, 3):
                f.write(json.dumps({"k": k, "status": "done", "done": "2026-10-30 10:17:27", "answer": "A"}) + "\n")
        self.assertEqual(steward.sync_inbox_md(self.cfg), 2)
        self.assertEqual(self.heads(), ["## 1. [DONE 2026-10-30 10:17 · A] q1", "## 2. q2",
                                        "## 3. [DONE 2026-10-30 10:17 · A] q3"])

    def test_no_letter_and_no_file(self):
        self.assertEqual(steward.sync_inbox_md(self.cfg), 0, "no INBOX.md yet: nothing to do")
        k = steward.add_inbox(self.rig, 1, "q", "body")
        steward.mark_inbox_done(self.cfg, k)
        self.assertRegex(self.heads()[0], r"^## 1\. \[DONE \d{4}-\d\d-\d\d \d\d:\d\d\] q$")


if __name__ == "__main__":
    unittest.main()
