#!/usr/bin/env python3
"""a paste_kick TUI's ready marker is per executor (`executors.paste_ready`), and the kick is
pasted as ONE bracketed paste followed by Enter.

No tmux, model or network: `engine.paste_kick` is driven with tmuxio.capture/send_text mocked, and
`tmuxio.send_text` is driven with tmuxio._run mocked to record the tmux argument list.

    python3 -m unittest tests/test_paste_kick.py -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOME = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HOME / "lib"))

import engine  # noqa: E402
import tmuxio  # noqa: E402
from config_parser import Config, DEFAULTS, _merge  # noqa: E402

GO_FOOTER = "Build · DeepSeek V4.1 Flash · OpenCode Go (default) OpenCode Go · high"
GO_FOOTER_AUTO = "Build auto · DeepSeek V4.1 Flash · OpenCode Go (default) OpenCode Go · high"
FREE_FOOTER = "Build auto · DeepSeek V4.1 Flash Free OpenCode · high"
GENERIC = "│ > "
# The marker measured on OpenCode v2.4.3.
S4_READY = r"Build( auto)? · .* · OpenCode Go"

# A variant whose base is the executors' own; paste_ready on the base must cover it.
VARIANTS = {"opencode_go": {"base": "opencode"}}


def config(executors: dict) -> Config:
    inst = Path(tempfile.mkdtemp(prefix="orch-pk-"))
    over = {"project": {"name": "pk", "workspace": ".", "root": ".",
                        "tmux_session": "pk", "reports_dir": "reports"},
            "executors": {"allowed": ["opencode", "opencode_go", "manual"], "variants": VARIANTS, **executors}}
    return Config(inst, _merge(DEFAULTS, over))


class PasteReady(unittest.TestCase):
    def rig(self, executors: dict):
        cfg = config(executors)
        for d in (cfg.state, cfg.prompts):
            d.mkdir(parents=True, exist_ok=True)
        return engine.Rig(cfg)

    def paste(self, rig, executor: str, pane: str):
        """Run one paste_kick against a pane showing `pane`; -> (pasted text or None, [(log, msg)])."""
        (rig.cfg.prompts / "r1.kick.txt").write_text("THE KICK\n")
        pasted, logs = [], []
        with mock.patch.object(engine.time, "sleep"), \
                mock.patch.object(engine.tmuxio, "capture", return_value=pane), \
                mock.patch.object(engine.tmuxio, "send_text",
                                  side_effect=lambda s, t, text, **kw: pasted.append(text) or True), \
                mock.patch.object(rig, "log", side_effect=lambda lane, msg: logs.append(msg)), \
                mock.patch.object(rig, "notify") as notify:
            rig.paste_kick("r1", "P", executor)
        return (pasted[0] if pasted else None), logs, notify

    # -- the marker is per executor -------------------------------------------------------------
    def test_own_marker_is_required_before_the_paste(self):
        rig = self.rig({"paste_kick": ["opencode"], "paste_ready": {"opencode": S4_READY}})
        # the generic prompt line is NOT enough for an executor with its own marker…
        text, logs, notify = self.paste(rig, "opencode", GENERIC)
        self.assertIsNone(text)
        self.assertTrue(any("kick paste FAILED" in m for m in logs), logs)
        notify.assert_called_once()
        # …the TUI's own footer is.
        text, logs, _ = self.paste(rig, "opencode", GO_FOOTER)
        self.assertEqual(text, "THE KICK\n")
        self.assertTrue(any("kick text pasted" in m for m in logs), logs)

    def test_default_marker_when_the_executor_has_no_entry(self):
        rig = self.rig({"paste_kick": ["opencode"], "paste_ready": {}})
        text, logs, _ = self.paste(rig, "opencode", GENERIC)
        self.assertEqual(text, "THE KICK\n")
        text, _, notify = self.paste(rig, "opencode", "nothing here")
        self.assertIsNone(text)
        notify.assert_called_once()

    def test_today_regex_still_matches_end_of_line_prompt(self):
        rig = self.rig({"paste_kick": ["opencode"], "paste_ready": {}})
        text, _, _ = self.paste(rig, "opencode", "\n\nsome output\ncwd$ cmd >\n")
        self.assertEqual(text, "THE KICK\n")

    def test_variant_is_covered_by_its_base_entry(self):
        rig = self.rig({"paste_kick": ["opencode", "opencode_go"], "paste_ready": {"opencode": S4_READY}})
        text, _, _ = self.paste(rig, "opencode_go", GO_FOOTER)
        self.assertEqual(text, "THE KICK\n")

    def test_executor_without_entry_elsewhere_in_the_table_uses_the_default(self):
        rig = self.rig({"paste_kick": ["opencode", "opencode_go"],
                        "paste_ready": {"opencode_go": S4_READY}})
        # the entry names the variant only: the base keeps the default marker
        text, _, _ = self.paste(rig, "opencode", GENERIC)
        self.assertEqual(text, "THE KICK\n")

    def test_the_rigs_measured_marker_matches_both_footer_states(self):
        rig = self.rig({"paste_kick": ["opencode"], "paste_ready": {"opencode": S4_READY}})
        for pane in (GO_FOOTER, GO_FOOTER_AUTO):
            text, _, _ = self.paste(rig, "opencode", pane)
            self.assertEqual(text, "THE KICK\n", pane)
        # the free-model footer (OpenCode's unavailable default) is never a ready marker
        text, _, notify = self.paste(rig, "opencode", FREE_FOOTER)
        self.assertIsNone(text)
        notify.assert_called_once()

    def test_a_bad_regex_is_named_and_notifies_instead_of_waiting_silently(self):
        rig = self.rig({"paste_kick": ["opencode"], "paste_ready": {"opencode": "([unclosed"}})
        text, logs, notify = self.paste(rig, "opencode", GO_FOOTER)
        self.assertIsNone(text)
        self.assertTrue(any("kick paste FAILED" in m and "not a valid regex" in m for m in logs), logs)
        notify.assert_called_once()


class SendText(unittest.TestCase):
    def test_paste_is_bracketed_and_followed_by_enter(self):
        calls = []

        class P:
            returncode = 0
            stdout = ""

        def fake(argv, data=None, **kw):
            calls.append((list(argv), data))
            return P()

        with mock.patch.object(tmuxio, "_run", side_effect=fake):
            self.assertTrue(tmuxio.send_text("rig", "r1", "line one\nline two\n"))
        load, paste, enter = [c for c in calls]
        self.assertEqual(load[0][0], "load-buffer")
        self.assertEqual(load[1], "line one\nline two\n", "the whole text goes in as one buffer")
        self.assertIn("-p", paste[0], "the paste must be a bracketed paste, not one Enter per line")
        self.assertEqual(paste[0][-1], "=rig:=r1")
        self.assertEqual(enter[0][:2], ["send-keys", "-t"])
        self.assertEqual(enter[0][-1], "Enter", "the paste must be submitted")


if __name__ == "__main__":
    unittest.main()
