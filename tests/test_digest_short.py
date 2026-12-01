#!/usr/bin/env python3
"""the short digest: the verdict and the ≤300-character message.

Throwaway instance, no engine, no model, no network: every trigger is planted in the sandbox's own
state and read back through the pure functions of lib/digest_short.py.

    python3 -m unittest tests/test_digest_short.py -v
    KEEP=1 python3 -m unittest tests/test_digest_short.py      # keep the sandbox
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
sys.path.insert(0, str(HOME / "lib"))

SBX = Path(tempfile.mkdtemp(prefix="orch-dshort-"))
WS = SBX / "cycle"
INST = WS / "ORCH"

# the full digest's phone copy as master @ e4f3570 renders it (digest.phone_text strips the ** and
# returns the text whole while it fits): pinned so a change to today's message fails here
DIGEST_FIXTURE = ("# rig — digest 2026-10-27 08:00 → 2026-10-27 18:00\n"
                  "\n"
                  "**Accepted:** 2 — r1, r2\n"
                  "**Now:** accepted 2\n"
                  "**Idle while work was left:** 0.4 h · **human touches:** 0\n")
PHONE_FIXTURE = ("# rig — digest 2026-10-27 08:00 → 2026-10-27 18:00\n"
                 "\n"
                 "Accepted: 2 — r1, r2\n"
                 "Now: accepted 2\n"
                 "Idle while work was left: 0.4 h · human touches: 0\n")


def setUpModule():
    WS.mkdir(parents=True)
    env = dict(os.environ, ORCH_INSTANCE=str(INST), ORCH_NO_SYSTEMD="1")
    for k in ("ORCH_ROW", "ORCH_KIND", "ORCH_PLAN_DIR"):
        env.pop(k, None)
    subprocess.run([str(HOME / "bin" / "orch"), "init", str(INST), "--name", "dshort",
                    "--session", f"orchds{os.getpid()}"], capture_output=True, text=True,
                   env=env, cwd=str(WS), check=True)
    os.environ["ORCH_INSTANCE"] = str(INST)


def tearDownModule():
    if os.environ.get("KEEP"):
        print(f"(sandbox kept: {SBX})")
        return
    shutil.rmtree(SBX, ignore_errors=True)


class Base(unittest.TestCase):
    """A clean rig state per test: no rows, no claims, no inbox, no pages, no phases, no hold."""

    def setUp(self):
        for sub in ("state", "control", "leases", "unblock"):
            d = INST / sub
            shutil.rmtree(d, ignore_errors=True)
            d.mkdir(parents=True, exist_ok=True)
        for f in list(INST.glob("queue_*.tsv")) + [INST / "phases.yaml"] + list((INST / "state").glob("*")):
            if f.exists():
                f.unlink()
        for p in (WS / "alerts", WS / "REPORTS", WS / "SCORECARD_HISTORY.tsv"):
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():            # a planted trigger never leaks into the next test
                p.unlink()
        from config_parser import load
        from engine import Rig
        self.cfg = load(str(INST))
        # a rig whose orch.yaml names no digest block gets config_parser.DEFAULTS["digest"] itself:
        # copy it so a planted key cannot leak into the next test (it is one dict, module-wide)
        self.cfg.data["digest"] = dict(self.cfg.data.get("digest") or {})
        self.rig = Rig(self.cfg)
        self.now = time.time()

    # -- planting ----------------------------------------------------------
    def lane(self, *ids: str, run: bool = True) -> None:
        """One lane, one row per id, nothing claimed."""
        (INST / "queue_R8.tsv").write_text(
            "".join(f"{i}\t-\t0\tmock\tPHASE_R8/{i}/PLAN.md\n" for i in ids))
        if run:
            (INST / "control" / "RUN_R8").write_text("1\n")

    def claim(self, rid: str, verdict: str, summary: str = "planted") -> None:
        (INST / "state" / f"{rid}.status").write_text(f"{verdict}\n{summary}\n")

    def result(self, rid: str, phase: str) -> None:
        (INST / "state" / f"{rid}.result.json").write_text(json.dumps({"phase": phase, "why": "planted"}))

    def json_state(self, *rel: str, doc: dict) -> None:
        f = INST / "state"
        for part in rel[:-1]:
            f = f / part
        f.mkdir(parents=True, exist_ok=True)
        (f / rel[-1]).write_text(json.dumps(doc))

    def page(self, page_class: str, row: str = "", ago: float = 60) -> None:
        rec = {"epoch": round(self.now - ago, 3), "ts": "2026-10-27 12:00", "urgency": "critical",
               "asked": "critical", "page_class": page_class, "row": row, "title": "planted"}
        with open(INST / "state" / "notify.jsonl", "a") as fh:
            fh.write(json.dumps(rec) + "\n")

    # -- reading -----------------------------------------------------------
    def verdict(self):
        import digest_short
        return digest_short.verdict(self.rig, self.now)

    def ids(self):
        return [r["id"] for r in self.verdict()[1]]

    def page_reason(self):
        return [r for r in self.verdict()[1] if r["id"] == "page"][0]


class Triggers(Base):
    def test_inbox_item_is_the_first_reason(self):
        import steward
        steward.add_inbox(self.rig, 1, "Deploy gate for the pilot", "body", row="r1")
        steward.add_inbox(self.rig, 1, "second item", "body")
        word, reasons = self.verdict()
        self.assertEqual(word, "TUNE IN")
        self.assertEqual(reasons[0]["id"], "inbox")
        self.assertEqual(reasons[0]["k"], 1)
        self.assertEqual(reasons[0]["text"], "inbox #1 Deploy gate for the pilot")
        import digest_short
        self.assertEqual(digest_short.format_message(word, reasons, {"busy": 4, "total": 14}, 300),
                         "TUNE IN — inbox #1 Deploy gate for the pilot · rig 4/14 busy")

    def test_route_a_row(self):
        self.lane("r1", "r2")
        self.claim("r1", "ROUTE_A", "the fence needs the Owner")
        self.assertEqual(self.verdict()[0], "TUNE IN")
        self.assertEqual(self.ids(), ["halted"])
        self.assertEqual(self.verdict()[1][0]["text"], "1 halted (r1)")

    def test_halted_row(self):
        self.lane("r1")
        self.result("r1", "halted")
        self.assertEqual(self.ids(), ["halted"])

    def test_blocked_row_alone_is_not_a_tune_in(self):
        self.lane("r1")
        self.claim("r1", "BLOCKED", "the unblocker is next")
        self.assertEqual(self.verdict(), ("OK", []), "a BLOCKED row is re-dispatched, never a TUNE IN")

    def test_idle_over_thirty_minutes_with_work_left(self):
        self.lane("r1")
        self.json_state("steward", "waits.json", doc={"rest": self.now - 31 * 60})
        self.assertEqual(self.verdict()[0], "TUNE IN")
        self.assertEqual(self.verdict()[1][0]["text"], "idle 31 min, work left")

    def test_idle_under_thirty_minutes_is_quiet(self):
        self.lane("r1")
        self.json_state("steward", "waits.json", doc={"rest": self.now - 10 * 60})
        self.assertEqual(self.verdict(), ("OK", []))

    def test_idle_without_the_stewards_record_is_quiet(self):
        self.lane("r1")             # at rest with work left, but the rest has no recorded start
        self.assertEqual(self.verdict(), ("OK", []))

    def test_idle_with_no_work_left_is_quiet(self):
        self.lane("r1")
        self.result("r1", "accepted")
        self.json_state("steward", "waits.json", doc={"rest": self.now - 3600})
        self.assertEqual(self.verdict(), ("OK", []))

    def test_phase_resting(self):
        self.lane("r1")
        self.json_state("phases.json", doc={"phases": {"PR": {"state": "rest", "caps": {"rows": 10},
                                                             "rounds": ["pr8"]}}})
        self.assertEqual(self.ids(), ["phase"])
        self.assertEqual(self.verdict()[1][0]["text"], "phase PR resting")

    def test_open_phase_is_quiet(self):
        self.lane("r1")
        self.json_state("phases.json", doc={"phases": {"PR": {"state": "open", "caps": {"rows": 10}}}})
        self.assertEqual(self.verdict(), ("OK", []))

    def test_spend_hold(self):
        self.lane("r1")
        self.json_state("spend", "hold.json",
                        doc={"opencode": {"state": "open", "since": int(self.now - 600), "reason": "cap"}})
        self.assertEqual(self.ids(), ["spend"])

    def test_pii_page_with_no_owner_answer(self):
        self.lane("r1")
        self.claim("r1", "BLOCKED", "the answer session has not run yet")
        self.page("pii", row="r1")
        self.assertIn("page", self.ids())
        self.assertEqual(self.page_reason()["text"], "pii page unanswered")

    def test_secret_page_with_no_owner_answer(self):
        self.lane("r1")
        self.claim("r1", "BLOCKED", "the answer session has not run yet")
        self.page("secret", row="r1")
        self.assertEqual(self.page_reason()["text"], "secret page unanswered")

    def test_pii_page_answered(self):
        self.lane("r1")
        self.claim("r1", "BLOCKED", "the answer session has not run yet")
        self.page("pii", row="r1")
        (INST / "control" / "ANSWER_r1.json").write_text(
            json.dumps({"row": "r1", "letter": "A", "epoch": int(self.now)}))
        self.assertEqual(self.verdict(), ("OK", []), "the Owner answered: nothing to tune in for")

    def test_pii_page_older_than_a_day_is_quiet(self):
        self.lane("r1")
        self.claim("r1", "BLOCKED", "the answer session has not run yet")
        self.page("pii", row="r1", ago=25 * 3600)
        self.assertEqual(self.verdict(), ("OK", []))

    def test_other_page_classes_are_quiet(self):
        self.lane("r1")
        self.page("spend", row="spend:3")
        self.page("engine_down")
        self.assertEqual(self.verdict(), ("OK", []))

    def test_alert_file(self):
        self.lane("r1")
        (WS / "alerts").mkdir(exist_ok=True)
        (WS / "alerts" / "deploy-halted.alert").write_text("deploy halted\n")
        self.assertEqual(self.verdict(), ("OK", []), "no digest.alert_glob: the trigger is off")
        self.cfg.data["digest"]["alert_glob"] = "alerts/*.alert"
        self.assertEqual(self.ids(), ["alert"])
        self.assertEqual(self.verdict()[1][0]["text"], "deploy or outage alert")

    def test_empty_alert_file_is_quiet(self):
        self.lane("r1")
        (WS / "alerts").mkdir(exist_ok=True)
        (WS / "alerts" / "empty.alert").write_text("")
        self.cfg.data["digest"]["alert_glob"] = "alerts/*.alert"
        self.assertEqual(self.verdict(), ("OK", []))

    def test_judge_red(self):
        self.lane("r1")
        d = WS / "REPORTS" / "STATUS"
        d.mkdir(parents=True, exist_ok=True)
        (d / "PLATFORM_STATUS_20261027_0600.md").write_text(
            "## TLDR\nTRAJECTORY: RED — to Mon 9 Nov\nBLOCKER: pr2\nL3: nothing yet\n")
        self.cfg.data["digest"]["judge_glob"] = "REPORTS/STATUS/PLATFORM_STATUS_*.md"
        self.assertEqual(self.ids(), ["judge"])
        self.assertEqual(self.verdict()[1][0]["text"], "judge RED")

    def test_judge_amber_or_green_is_quiet(self):
        self.lane("r1")
        d = WS / "REPORTS" / "STATUS"
        d.mkdir(parents=True, exist_ok=True)
        (d / "PLATFORM_STATUS_20261027_0600.md").write_text("TRAJECTORY: AMBER — to Mon 9 Nov\n")
        self.cfg.data["digest"]["judge_glob"] = "REPORTS/STATUS/PLATFORM_STATUS_*.md"
        self.assertEqual(self.verdict(), ("OK", []))

    def test_only_the_newest_judge_report_counts(self):
        self.lane("r1")
        d = WS / "REPORTS" / "STATUS"
        d.mkdir(parents=True, exist_ok=True)
        old = d / "PLATFORM_STATUS_20261027_0600.md"
        old.write_text("TRAJECTORY: RED — to Mon 9 Nov\n")
        os.utime(old, (self.now - 7200, self.now - 7200))
        (d / "PLATFORM_STATUS_20261027_1800.md").write_text("TRAJECTORY: GREEN — to Mon 9 Nov\n")
        self.cfg.data["digest"]["judge_glob"] = "REPORTS/STATUS/PLATFORM_STATUS_*.md"
        self.assertEqual(self.verdict(), ("OK", []), "the newest report is the judge's verdict")

    def test_all_eight_triggers_in_one_pass(self):
        import steward
        self.lane("r1", "r2")
        self.claim("r1", "ROUTE_A", "fence")
        self.result("r2", "halted")
        steward.add_inbox(self.rig, 1, "an item", "body")
        self.page("pii", row="r1")
        self.json_state("steward", "waits.json", doc={"rest": self.now - 3600})
        self.json_state("phases.json", doc={"phases": {"PR": {"state": "rest", "caps": {}}}})
        self.json_state("spend", "hold.json", doc={"opencode": {"state": "open", "since": int(self.now)}})
        (WS / "alerts").mkdir(exist_ok=True)
        (WS / "alerts" / "x.alert").write_text("x\n")
        d = WS / "REPORTS" / "STATUS"
        d.mkdir(parents=True, exist_ok=True)
        (d / "PLATFORM_STATUS_20261027_0600.md").write_text("TRAJECTORY: RED — to Mon 9 Nov\n")
        self.cfg.data["digest"].update(alert_glob="alerts/*.alert",
                                       judge_glob="REPORTS/STATUS/PLATFORM_STATUS_*.md")
        self.assertEqual(self.ids(), ["inbox", "halted", "idle", "phase", "spend", "page", "alert", "judge"])


class Message(Base):
    def test_ok_shape(self):
        import digest_short
        self.lane("r1")
        word, reasons = self.verdict()
        facts = {"busy": 4, "total": 14, "closed": 9, "k": "4.2", "d": "+0.1", "judge": "06:00"}
        self.assertEqual(digest_short.format_message(word, reasons, facts, 300),
                         "OK · 4/14 busy · 9 closed · K2–K7 4.2/slip (+0.1) · judge 06:00")

    def test_ok_without_a_scorecard_or_a_judge_clock(self):
        import digest_short
        self.assertEqual(digest_short.format_message("OK", [], {"busy": 0, "total": 0, "closed": 0}, 300),
                         "OK · 0/0 busy · 0 closed")

    def test_truncated_at_300_with_the_verdict_first(self):
        import digest_short
        reasons = [{"id": "inbox", "text": "inbox #1 " + "a very long planted reason " * 20}]
        msg = digest_short.format_message("TUNE IN", reasons, {"busy": 3, "total": 40}, 300)
        self.assertEqual(len(msg), 300, msg)
        self.assertTrue(msg.startswith("TUNE IN — inbox #1 "), msg)
        self.assertTrue(msg.endswith("…"), msg)

    def test_a_long_inbox_title_still_fits_the_phone(self):
        import digest_short
        self.lane("r1")
        import steward
        steward.add_inbox(self.rig, 1, "a " + "very long item " * 40, "body")
        word, reasons = self.verdict()
        msg = digest_short.format_message(word, reasons, {"busy": 3, "total": 40}, 300)
        self.assertLessEqual(len(msg), 300, msg)
        self.assertTrue(msg.startswith("TUNE IN — inbox #1 a very long item "), msg)
        self.assertLessEqual(len(reasons[0]["title"]), 40)

    def test_no_member_data_in_the_message(self):
        import digest_short
        self.lane("r1")
        import steward
        steward.add_inbox(self.rig, 1, "case 0101901234 mail anna@example.com and 123456", "body")
        word, reasons = self.verdict()
        msg = digest_short.format_message(word, reasons, {"busy": 1, "total": 1}, 300)
        self.assertNotIn("@", msg)
        self.assertNotRegex(msg, r"\d{6,}")
        self.assertIn("…", msg)
        self.assertTrue(msg.startswith("TUNE IN — "))

    def test_title_is_cut_at_40_characters(self):
        import digest_short
        self.assertEqual(digest_short.cut("y" * 60), "y" * 39 + "…")
        self.assertEqual(digest_short.cut("short"), "short")


class Robust(Base):
    def test_an_unreadable_trigger_is_no_signal(self):
        import steward
        orig = steward.inbox_items

        def boom(cfg):
            raise OSError("unreadable")

        steward.inbox_items = boom
        try:
            self.assertEqual(self.verdict(), ("OK", []),
                             "a trigger it cannot read must never break the engine tick")
        finally:
            steward.inbox_items = orig

    def test_a_judge_glob_matching_a_directory_is_no_signal(self):
        self.lane("r1")
        (WS / "REPORTS" / "STATUS" / "PLATFORM_STATUS_x.md").mkdir(parents=True)
        self.cfg.data["digest"]["judge_glob"] = "REPORTS/STATUS/PLATFORM_STATUS_*.md"
        self.assertEqual(self.verdict(), ("OK", []))

    def test_a_corrupt_page_record_is_no_signal(self):
        self.lane("r1")
        good = json.dumps({"epoch": round(self.now - 60, 3), "page_class": "pii", "row": ""})
        (INST / "state" / "notify.jsonl").write_text("not json\n" + good + "\n")
        self.assertEqual(self.ids(), ["page"], "the readable pii line still counts")
        (INST / "state" / "notify.jsonl").write_text("not json\n" + json.dumps({"page_class": "pii"}) + "\n")
        self.assertEqual(self.verdict(), ("OK", []), "nothing readable: no signal, no exception")


class NoNewKeys(Base):
    """A rig that names none of the digest keys sends exactly what it sends today ."""

    def test_phone_text_is_unchanged(self):
        import digest
        # the quiet mode registered the keys this row's module reads in config_parser.DEFAULTS["digest"], so a rig
        # that names none of them carries their inert defaults — and today's phone text is still what it
        # sends (the quiet-mode suite pins the whole full-mode tick against master's output byte for byte)
        new = ("max_chars", "quiet", "heartbeat", "alert_glob", "judge_glob", "scorecard_file", "scorecard_column")
        self.assertEqual({k: self.cfg.data["digest"][k] for k in new},
                         dict(max_chars=0, quiet=False, heartbeat=["08:00", "20:00"], alert_glob="",
                              judge_glob="", scorecard_file="", scorecard_column=""),
                         "every key this row adds defaults to inert")
        self.assertEqual(digest.phone_text(DIGEST_FIXTURE), PHONE_FIXTURE)

    def test_no_digest_key_means_ok_and_the_segments_are_omitted(self):
        import digest_short
        self.lane("r1")
        word, reasons = self.verdict()
        self.assertEqual((word, reasons), ("OK", []))
        facts = digest_short.facts_for(self.rig)
        self.assertEqual(facts["k"], None, "no digest.scorecard_file: no K2–K7 segment")
        self.assertEqual(facts["judge"], "")
        self.assertEqual(digest_short.format_message(word, reasons, facts, 300), "OK · 0/1 busy · 0 closed")

    def test_no_max_chars_means_the_full_message(self):
        import digest_short
        self.lane("r1")
        long_why = "z " * 400
        msg = digest_short.format_message("TUNE IN", [{"id": "inbox", "text": long_why}], {"busy": 0, "total": 1})
        self.assertGreater(len(msg), 300, "the short form is only for a rig that sets digest.max_chars")


class Facts(Base):
    def test_busy_and_closed_are_measured_from_the_rows(self):
        import digest_short
        self.lane("r1", "r2", "r3")
        self.result("r1", "accepted")
        self.result("r2", "parked")
        facts = digest_short.facts_for(self.rig)
        self.assertEqual(facts["closed"], 1)
        self.assertEqual(facts["total"], 1, "a parked row is a named carry, not work left")
        self.assertEqual(facts["busy"], 0)

    def test_the_scorecard_column_and_its_delta(self):
        import digest_short
        self.lane("r1")
        (WS / "SCORECARD_HISTORY.tsv").write_text(
            "time\trun_id\tPR1\tPR1.K2\n"
            "t1\trun1\t3\tNA\n"
            "t2\trun2\t5\t4.0\n"
            "t3\trun3\t6\t4.2\n")
        self.cfg.data["digest"].update(scorecard_file="SCORECARD_HISTORY.tsv", scorecard_column="PR1.K2")
        facts = digest_short.facts_for(self.rig)
        self.assertEqual((facts["k"], facts["d"]), ("4.2", "+0.2"))
        self.assertEqual(digest_short.format_message("OK", [], dict(facts, busy=0, total=1, closed=0), 300),
                         "OK · 0/1 busy · 0 closed · K2–K7 4.2/slip (+0.2)")

    def test_an_na_column_is_omitted_never_zero(self):
        import digest_short
        self.lane("r1")
        (WS / "SCORECARD_HISTORY.tsv").write_text("time\tPR1.K2\nt1\tNA\nt2\tNA\n")
        self.cfg.data["digest"].update(scorecard_file="SCORECARD_HISTORY.tsv", scorecard_column="PR1.K2")
        facts = digest_short.facts_for(self.rig)
        self.assertEqual((facts["k"], facts["d"]), (None, None))


if __name__ == "__main__":
    unittest.main()
