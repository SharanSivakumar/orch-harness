#!/usr/bin/env python3
"""the short digest's quiet mode: the tick, the immediate TUNE IN, the heartbeat and the TLDR.

Throwaway instance, no engine, no model, no network: `digest.push` is replaced by a recorder, so a
test reads exactly the bodies that would reach the phone, and `digest.tick(rig, now)` takes the time
(it defaults to now), so "08:30 → 19:59" is a simulation, not a wait.

    python3 -m unittest tests/test_digest_quiet.py -v
    KEEP=1 python3 -m unittest tests/test_digest_quiet.py      # keep the sandbox
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HOME / "lib"))

SBX = Path(tempfile.mkdtemp(prefix="orch-dquiet-"))
ORCH_YAML = ""
WS = SBX / "cycle"
INST = WS / "ORCH"

# `digest.render` + `digest.phone_text` as the previous release produce them for the
# state FullMode.plant_fixture() plants — a copy of today's output, not a re-derivation. norm() below
# hides only the first line's rig name and time window; every other byte is compared.
FIXTURE_MD = """# dquiet — digest <window>

**Accepted:** 1 — r1
**Now:** parked 1
**Parked (named carries):** r2 (a named carry)
**Idle while work was left:** 0.0 h · **human touches:** 0
**Steward:** 0 incident(s) opened, 0 closed, 0 act(s), 0 provisional ruling(s)

## Your inbox — 1 open (nothing here paged you)

- **1. Deploy gate for the pilot** (row r1, 2026-10-28 07:10:00) — steward/INBOX.md
"""
FIXTURE_PHONE = """# dquiet — digest <window>

Accepted: 1 — r1
Now: parked 1
Parked (named carries): r2 (a named carry)
Idle while work was left: 0.0 h · human touches: 0
Steward: 0 incident(s) opened, 0 closed, 0 act(s), 0 provisional ruling(s)

## Your inbox — 1 open (nothing here paged you)

- 1. Deploy gate for the pilot (row r1, 2026-10-28 07:10:00) — steward/INBOX.md
"""



def at(hh: int, mm: int = 0, ss: int = 0, day: int = 28) -> float:
    """A fixed local epoch (2026-10-28 unless a test moves the day) so 08:00 is 08:00 every run."""
    return float(time.mktime((2026, 10, day, hh, mm, ss, 0, 0, -1)))


def norm(text: str) -> str:
    """A digest with its first line's rig name and window blanked: the clock is not the content."""
    return re.sub(r"^# .*$", "# <rig> — digest <window>", text, count=1, flags=re.M)


def setUpModule():
    global ORCH_YAML
    WS.mkdir(parents=True)
    env = dict(os.environ, ORCH_INSTANCE=str(INST), ORCH_NO_SYSTEMD="1")
    for k in ("ORCH_ROW", "ORCH_KIND", "ORCH_PLAN_DIR"):
        env.pop(k, None)
    subprocess.run([str(HOME / "bin" / "orch"), "init", str(INST), "--name", "dquiet",
                    "--session", f"orchdq{os.getpid()}"], capture_output=True, text=True,
                   env=env, cwd=str(WS), check=True)
    os.environ["ORCH_INSTANCE"] = str(INST)
    ORCH_YAML = (INST / "orch.yaml").read_text()


def tearDownModule():
    if os.environ.get("KEEP"):
        print(f"(sandbox kept: {SBX})")
        return
    shutil.rmtree(SBX, ignore_errors=True)


class Base(unittest.TestCase):
    """A clean rig state per test: no rows, no claims, no inbox, no pages, no phases, no hold."""

    def setUp(self):
        (INST / "orch.yaml").write_text(ORCH_YAML)     # a lint test's edit never leaks into the next one
        for sub in ("state", "control", "leases", "unblock", "digest"):
            d = INST / sub
            shutil.rmtree(d, ignore_errors=True)
            d.mkdir(parents=True, exist_ok=True)
        for f in list(INST.glob("queue_*.tsv")) + [INST / "phases.yaml"]:
            f.unlink(missing_ok=True)
        for p in (WS / "alerts", WS / "REPORTS", WS / "SCORECARD_HISTORY.tsv"):
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink()
        from config_parser import load
        from engine import Rig
        import digest
        self.cfg = load(str(INST))
        # config_parser.DEFAULTS["digest"] is one dict (and its lists) module-wide: copy it so a planted
        # key cannot leak into the next test
        self.cfg.data["digest"] = dict(self.cfg.data.get("digest") or {})
        self.cfg.data["digest"]["times"] = ["08:00", "18:00"]
        self.rig = Rig(self.cfg)
        self.digest = digest
        self.pushed = []
        self._push = digest.push
        digest.push = lambda cfg, body, title="digest": self.pushed.append(body)

    def tearDown(self):
        self.digest.push = self._push

    # -- planting ----------------------------------------------------------
    def lane(self, *ids: str, run: bool = True) -> None:
        """One lane, one row per id, nothing claimed."""
        (INST / "queue_R8.tsv").write_text(
            "".join(f"{i}\t-\t0\tmock\tPHASE_R8/{i}/PLAN.md\n" for i in ids))
        if run:
            (INST / "control" / "RUN_R8").write_text("1\n")

    def result(self, rid: str, phase: str, **extra) -> None:
        (INST / "state" / f"{rid}.result.json").write_text(
            json.dumps({"phase": phase, "why": "planted", **extra}))

    def short(self, **over) -> None:
        """The PLAN's fixture rig: `max_chars: 300, quiet: true`, heartbeats 08:00 and 20:00."""
        keys = dict(max_chars=300, quiet=True, heartbeat=["08:00", "20:00"])
        keys.update(over)
        self.cfg.data["digest"].update(keys)

    def judge_file(self, body: str, name: str = "PLATFORM_STATUS_20261028_0600.md") -> Path:
        d = WS / "REPORTS" / "STATUS"
        d.mkdir(parents=True, exist_ok=True)
        f = d / name
        f.write_text(body)
        self.cfg.data["digest"]["judge_glob"] = "REPORTS/STATUS/PLATFORM_STATUS_*.md"
        return f

    # -- acting ------------------------------------------------------------
    def tick(self, now: float) -> None:
        self.digest.tick(self.rig, now)

    def tick_at(self, hh: int, mm: int = 0, ss: int = 0, day: int = 28) -> None:
        self.tick(at(hh, mm, ss, day))

    def sent(self):
        return list(self.pushed)

    # -- the yaml the CLI reads -------------------------------------------
    def set_yaml(self, digest: dict) -> None:
        """Edit the sandbox's orch.yaml `digest:` block the way an operator would (`orch lint` reads it)."""
        import yaml
        f = INST / "orch.yaml"
        data = yaml.safe_load(f.read_text())
        data.setdefault("digest", {}).update(digest)
        f.write_text(yaml.safe_dump(data, sort_keys=False))

    def lint(self):
        """Run the real CLI, as a reviewer would: `orch lint` on this instance."""
        env = dict(os.environ, ORCH_INSTANCE=str(INST), ORCH_NO_SYSTEMD="1")
        p = subprocess.run([str(HOME / "bin" / "orch"), "lint"], capture_output=True, text=True, env=env)
        return p.returncode, p.stdout + p.stderr


class Quiet(Base):
    """silence between the heartbeats means nothing needs the Owner."""

    def test_the_acceptance_scenario(self):
        """The PLAN's acceptance: 08:30–19:59 silent, one TUNE IN on an item, one OK at 20:00, ≤ 300."""
        self.short()
        self.lane("r1")
        self.tick_at(8, 0)                                   # the 08:00 heartbeat
        self.assertEqual(len(self.sent()), 1, self.sent())
        self.assertTrue(self.sent()[0].startswith("OK · "), self.sent()[0])
        t, end = at(8, 30), at(11, 55)
        while t <= end:                                      # a tick every 5 minutes, no trigger
            self.tick(t)
            t += 300
        self.assertEqual(self.sent()[1:], [], "quiet mode sends nothing between the heartbeats")
        import steward
        k = steward.add_inbox(self.rig, 1, "Deploy gate for the pilot", "body", row="r1")
        self.tick_at(12, 0)                                  # the next evaluation, within one tick
        self.assertEqual(len(self.sent()), 2, self.sent())
        self.assertTrue(self.sent()[1].startswith("TUNE IN — inbox #1 Deploy gate for the pilot · rig "),
                        self.sent()[1])
        t = at(12, 5)
        while t <= at(19, 59):                               # the rest of the day, same signature
            self.tick(t)
            t += 300
        self.assertEqual(len(self.sent()), 2, self.sent())
        self.assertTrue(list((INST / "digest").glob("*_1800.md")),
                        "the 18:00 slot still writes its full digest, it is just not sent")
        steward.mark_inbox_done(self.cfg, k)                 # the Owner answered: OK again, silently
        self.tick_at(19, 59)
        self.assertEqual(len(self.sent()), 2, "the OK clears the signature without a message")
        self.tick_at(20, 0)                                  # the 20:00 heartbeat
        self.assertEqual(len(self.sent()), 3, self.sent())
        self.assertTrue(self.sent()[2].startswith("OK · "), self.sent()[2])
        self.assertTrue(all(len(m) <= 300 for m in self.sent()), [len(m) for m in self.sent()])

    def test_an_inbox_item_sends_one_tune_in_at_once(self):
        self.short()
        self.lane("r1")
        self.tick_at(8, 0)
        self.assertEqual(len(self.sent()), 1)
        import steward
        steward.add_inbox(self.rig, 1, "Deploy gate for the pilot", "body", row="r1")
        self.tick_at(12, 0)                                  # the next evaluation, not the next heartbeat
        self.assertEqual(len(self.sent()), 2, self.sent())
        self.assertTrue(self.sent()[1].startswith("TUNE IN — inbox #1 Deploy gate for the pilot · rig "),
                        self.sent()[1])
        self.tick_at(12, 0, 15)                              # 15 s later: inside the 120 s window
        self.assertEqual(len(self.sent()), 2, "one TUNE IN, never twice")
        self.tick_at(12, 2, 30)                              # a new evaluation, same signature
        self.assertEqual(len(self.sent()), 2, "the same signature is re-sent only at the heartbeat")

    def test_the_same_signature_is_repeated_only_at_the_heartbeat(self):
        self.short()
        self.lane("r1")
        import steward
        steward.add_inbox(self.rig, 1, "Deploy gate for the pilot", "body", row="r1")
        self.tick_at(12, 0)
        self.assertEqual(len(self.sent()), 1)
        self.tick_at(18, 0)                                  # a times slot, not a heartbeat: silent
        self.assertEqual(len(self.sent()), 1, self.sent())
        self.tick_at(20, 0)                                  # the heartbeat repeats it
        self.assertEqual(len(self.sent()), 2, self.sent())
        self.assertTrue(self.sent()[1].startswith("TUNE IN — inbox #1"), self.sent()[1])

    def test_ok_clears_the_signature(self):
        self.short()
        self.lane("r1")
        import steward
        k = steward.add_inbox(self.rig, 1, "Deploy gate for the pilot", "body", row="r1")
        self.tick_at(12, 0)
        self.assertEqual(len(self.sent()), 1)
        steward.mark_inbox_done(self.cfg, k)                 # the Owner answered
        self.tick_at(12, 5)
        self.assertEqual(len(self.sent()), 1, "OK is not a phone message in quiet mode")
        steward.add_inbox(self.rig, 1, "Deploy gate for the pilot", "body", row="r1")
        self.tick_at(12, 10)
        self.assertEqual(len(self.sent()), 2, "the OK cleared the signature, so the trigger fires again")
        self.assertTrue(self.sent()[1].startswith("TUNE IN — "), self.sent()[1])

    def test_quiet_false_sends_the_short_message_at_every_slot(self):
        self.short(quiet=False)
        self.lane("r1")
        self.tick_at(8, 0)
        self.tick_at(18, 0)
        self.tick_at(20, 0)
        self.assertEqual(len(self.sent()), 3, self.sent())
        self.assertTrue(all(m.startswith("OK · ") for m in self.sent()), self.sent())
        self.assertTrue(all(len(m) <= 300 for m in self.sent()))

    def test_a_heartbeat_slot_outside_times_still_fires(self):
        self.short()
        self.lane("r1")
        self.cfg.data["digest"]["times"] = ["08:00", "18:00"]
        self.tick_at(8, 0)
        self.tick_at(18, 0)
        self.assertEqual(len(self.sent()), 1, "18:00 is a times slot, not a heartbeat")
        self.tick_at(20, 0)
        self.assertEqual(len(self.sent()), 2, "00:20 is a heartbeat, and it fires even though times omits it")

    def test_no_member_data_in_any_message(self):
        self.short()
        self.lane("r1")
        import steward
        steward.add_inbox(self.rig, 1, "case 0101901234 mail anna@example.com", "body", row="r1")
        self.tick_at(12, 0)
        msg = self.sent()[0]
        self.assertNotIn("@", msg)
        self.assertNotRegex(msg, r"\d{6,}")
        self.assertTrue(msg.startswith("TUNE IN — "))


class Tldr(Base):
    """the judge's 3-line TLDR as a second message after a heartbeat."""

    def test_the_tldr_is_a_second_message_after_the_heartbeat(self):
        self.short()
        self.lane("r1")
        self.judge_file("## TLDR\nTRAJECTORY: GREEN — to Mon 9 Nov\nBLOCKER: none\nL3: 2/3 judged\n")
        self.tick_at(8, 0)
        self.assertEqual(len(self.sent()), 2, self.sent())
        self.assertTrue(self.sent()[0].startswith("OK · "), self.sent()[0])
        self.assertEqual(self.sent()[1], "TRAJECTORY: GREEN — to Mon 9 Nov\nBLOCKER: none\nL3: 2/3 judged")
        self.assertTrue(all(len(m) <= 300 for m in self.sent()))

    def test_the_tldr_does_not_follow_an_immediate_tune_in(self):
        self.short()
        self.lane("r1")
        self.judge_file("## TLDR\nTRAJECTORY: GREEN — to Mon 9 Nov\nBLOCKER: none\nL3: 2/3 judged\n")
        self.tick_at(8, 0)
        self.assertEqual(len(self.sent()), 2, self.sent())     # the heartbeat and its TLDR
        import steward
        steward.add_inbox(self.rig, 1, "Deploy gate for the pilot", "body", row="r1")
        self.tick_at(12, 0)
        self.assertEqual(len(self.sent()), 3, "the TLDR follows a heartbeat, not a TUNE IN")
        self.assertTrue(self.sent()[2].startswith("TUNE IN — "), self.sent()[2])

    def test_the_tldr_goes_once_per_newer_report(self):
        self.short(times=["08:00", "20:00"])
        self.lane("r1")
        f = self.judge_file("## TLDR\nTRAJECTORY: GREEN — to Mon 9 Nov\nBLOCKER: none\nL3: 2/3 judged\n")
        self.tick_at(8, 0)
        self.assertEqual(len(self.sent()), 2)
        self.tick_at(20, 0)                                  # same report: the heartbeat alone
        self.assertEqual(len(self.sent()), 3, self.sent())
        self.assertTrue(self.sent()[2].startswith("OK · "))
        m = f.stat().st_mtime
        os.utime(f, (m + 10, m + 10))                        # the judge wrote a newer report
        self.tick_at(8, 0, day=29)
        self.assertEqual(len(self.sent()), 5, self.sent())
        self.assertEqual(self.sent()[4].splitlines()[0], "TRAJECTORY: GREEN — to Mon 9 Nov")

    def test_no_judge_glob_means_no_second_message(self):
        self.short()
        self.lane("r1")
        self.judge_file("## TLDR\nTRAJECTORY: GREEN — to Mon 9 Nov\n")
        del self.cfg.data["digest"]["judge_glob"]
        self.tick_at(8, 0)
        self.assertEqual(len(self.sent()), 1)

    def test_a_long_or_dirty_tldr_is_cut_and_scrubbed(self):
        self.short()
        self.lane("r1")
        self.judge_file("## TLDR\nTRAJECTORY: GREEN — " + "y" * 400 + "\nBLOCKER: case 0101901234\n"
                        "L3: anna@example.com\n")
        self.tick_at(8, 0)
        body = self.sent()[1]
        self.assertLessEqual(len(body), 300, len(body))
        self.assertTrue(body.endswith("…"), body)
        self.assertNotIn("@", body)
        self.assertNotRegex(body, r"\d{6,}")


class FullMode(Base):
    """A rig that names none of the quiet mode's keys sends exactly what it sends at the previous release."""

    def plant_fixture(self):
        """The planted state the fixture was generated from (the previous release, same state).

        The inbox record is written, not `steward.add_inbox`-ed: its timestamp must be a planted one,
        or the digest would carry the clock of the run and nothing could be compared byte for byte.
        """
        self.lane("r1", "r2")
        (INST / "state" / "attempts.jsonl").write_text(json.dumps(
            {"ts": "2026-10-28 07:10:00", "epoch": int(at(7, 10)), "id": "r1", "event": "accept"}) + "\n")
        self.result("r1", "accepted")
        self.result("r2", "parked", park_reason="a named carry")
        sdir = INST / "state" / "steward"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "inbox.jsonl").write_text(json.dumps(
            {"k": 1, "ts": "2026-10-28 07:10:00", "epoch": int(at(7, 10)), "incident": 1, "row": "r1",
             "title": "Deploy gate for the pilot", "body": "planted body", "by": "engine",
             "status": "open"}) + "\n")

    def test_a_rig_with_no_new_keys_is_byte_identical(self):
        keys = ("max_chars", "quiet", "heartbeat", "alert_glob", "judge_glob",
                "scorecard_file", "scorecard_column")
        self.assertEqual({k: self.cfg.data["digest"][k] for k in keys},
                         dict(max_chars=0, quiet=False, heartbeat=["08:00", "20:00"], alert_glob="",
                              judge_glob="", scorecard_file="", scorecard_column=""),
                         "the new keys default to inert: this rig names none of them")
        self.plant_fixture()
        self.tick_at(8, 0)
        self.assertEqual(len(self.sent()), 1, self.sent())
        md = (INST / "digest" / "2026-10-28_0800.md").read_text()
        self.assertEqual(norm(md), norm(FIXTURE_MD), "the full digest is today's, byte for byte")
        self.assertEqual(norm(self.sent()[0]), norm(FIXTURE_PHONE),
                         "the phone copy is today's, byte for byte")
        self.assertEqual(self.sent()[0], self.digest.phone_text(md),
                         "the phone gets the phone copy of the file it stored, not a short line")
        self.assertFalse(self.sent()[0].startswith(("OK", "TUNE IN")), self.sent()[0][:60])

    def test_full_mode_still_sends_at_every_slot(self):
        self.lane("r1")
        self.tick_at(8, 0)
        self.tick_at(18, 0)
        self.tick_at(20, 0)
        self.assertEqual(len(self.sent()), 2, "08:00 and 18:00 send; 20:00 is no slot of digest.times")
        self.assertTrue(all(m.startswith("# ") for m in self.sent()), [m[:20] for m in self.sent()])
        self.assertTrue(any(p.name == "2026-10-28_1800.md" for p in (INST / "digest").glob("*.md")))


class Lint(Base):
    """`orch lint`: an unknown or ill-typed digest key is an error; quiet without max_chars a warning."""

    def test_max_chars_must_be_an_int(self):
        self.lane("r1")
        self.set_yaml({"max_chars": "300"})
        rc, out = self.lint()
        self.assertEqual(rc, 1, out)
        self.assertIn("ERROR  digest.max_chars", out)
        self.set_yaml({"max_chars": 300})
        rc, out = self.lint()
        self.assertNotIn("digest.max_chars", out)

    def test_quiet_without_max_chars_warns(self):
        self.lane("r1")
        self.set_yaml({"quiet": True})
        rc, out = self.lint()
        self.assertIn("warn   digest.quiet", out)
        self.assertNotIn("ERROR  digest.quiet", out)

    def test_an_unknown_or_ill_typed_key_is_an_error(self):
        self.lane("r1")
        self.set_yaml({"max_char": 300})
        rc, out = self.lint()
        self.assertEqual(rc, 1, out)
        self.assertIn("ERROR  digest.max_char: unknown key", out)
        self.set_yaml({"heartbeat": ["8:00"]})
        rc, out = self.lint()
        self.assertIn("ERROR  digest.heartbeat", out)

    def test_the_plan_s_fixture_rig_lints_clean_of_digest_errors(self):
        self.lane("r1")
        self.set_yaml({"max_chars": 300, "quiet": True, "heartbeat": ["08:00", "20:00"],
                       "times": ["08:00", "18:00"]})
        rc, out = self.lint()
        self.assertNotIn("digest.", "\n".join(ln for ln in out.splitlines() if "ERROR" in ln or "warn" in ln),
                         out)


if __name__ == "__main__":
    unittest.main()
