#!/usr/bin/env python3
"""Content idle (lib/engine.py pane_sig / content_idle): a pane whose only change is a ticking status timer or a
spinner glyph counts as idle; real output resets it. Pure functions: no tmux, no engine, no model.

    python3 -m unittest tests/test_content_idle.py -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import engine  # noqa: E402

WEDGED_A = ["  Waiting for its completion notification before committing.", "> ",
            "⠋ Reading ... · 50m20s", "? for shortcuts      Gemini 4 Argon · high"]
WEDGED_B = ["  Waiting for its completion notification before committing.", "> ",
            "⠙ Reading ... · 50m21s", "? for shortcuts      Gemini 4 Argon · high"]
CLAUDE_A = ["✻ Brewed for 43s · done 16:55", "❯ ", "  ◯ general-purpose  Comparing keys … 5m 9s · ↓ 101.3k tokens"]
CLAUDE_B = ["✶ Brewed for 44s · done 16:55", "❯ ", "  ◯ general-purpose  Comparing keys … 5m 10s · ↓ 101.9k tokens"]
WORKING = ["  Waiting for its completion notification before committing.", "> ",
           "⠋ Reading ... · 50m21s", "  Ran pytest tests/ : 9 passed", "? for shortcuts      Gemini 4 Argon · high"]


class ContentIdle(unittest.TestCase):
    def test_timer_tick_is_not_a_change(self):
        self.assertEqual(engine.pane_sig(WEDGED_A), engine.pane_sig(WEDGED_B))
        self.assertEqual(engine.pane_sig(CLAUDE_A), engine.pane_sig(CLAUDE_B))

    def test_real_output_is_a_change(self):
        self.assertNotEqual(engine.pane_sig(WEDGED_B), engine.pane_sig(WORKING))

    def test_idle_grows_on_timer_only_and_resets_on_output(self):
        seen = {}
        self.assertEqual(engine.content_idle(seen, "r1", WEDGED_A, 1000.0), 0.0)
        self.assertEqual(engine.content_idle(seen, "r1", WEDGED_B, 1600.0), 600.0)
        self.assertEqual(engine.content_idle(seen, "r1", WEDGED_A, 2300.0), 1300.0)
        self.assertEqual(engine.content_idle(seen, "r1", WORKING, 2400.0), 0.0)
        self.assertEqual(engine.content_idle(seen, "r1", WORKING, 2500.0), 100.0)

    def test_sessions_are_separate(self):
        seen = {}
        engine.content_idle(seen, "r1", WEDGED_A, 0.0)
        self.assertEqual(engine.content_idle(seen, "r2", WEDGED_A, 500.0), 0.0)
        self.assertEqual(engine.content_idle(seen, "r1", WEDGED_A, 500.0), 500.0)


if __name__ == "__main__":
    unittest.main()
