#!/usr/bin/env python3
"""Rate-limit resume jitter (lib/engine.py limit_resume_due): pure function, no tmux, no engine, no model.

    python3 -m unittest tests/test_limit_jitter.py -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import engine  # noqa: E402


class LimitJitter(unittest.TestCase):
    def test_default_is_the_old_fixed_900(self):
        for sid in ("srA1", "rv-srA1-1", "x"):
            self.assertEqual(engine.limit_resume_due(sid, 1000, {}), 1900)

    def test_base_is_configurable(self):
        self.assertEqual(engine.limit_resume_due("a", 0, {"limit_resume_secs": 300}), 300)

    def test_offset_stays_in_range_and_is_deterministic(self):
        ex = {"limit_resume_secs": 600, "limit_resume_jitter_secs": 300}
        for i in range(200):
            due = engine.limit_resume_due(f"row{i}", 5000, ex)
            self.assertGreaterEqual(due, 5600)
            self.assertLessEqual(due, 5900)
            self.assertEqual(due, engine.limit_resume_due(f"row{i}", 5000, ex))

    def test_sessions_limited_together_spread_out(self):
        ex = {"limit_resume_secs": 600, "limit_resume_jitter_secs": 300}
        dues = {engine.limit_resume_due(f"row{i}", 5000, ex) for i in range(10)}
        self.assertGreaterEqual(len(dues), 8)   # 10 sessions hit at the same second retry at (nearly) all different times

    def test_offset_changes_between_cycles(self):
        ex = {"limit_resume_secs": 600, "limit_resume_jitter_secs": 300}
        offs = {engine.limit_resume_due("srM10a", last, ex) - last for last in range(0, 6000, 600)}
        self.assertGreater(len(offs), 1)


if __name__ == "__main__":
    unittest.main()
