#!/usr/bin/env python3
"""The short digest (v3, an Owner ruling): one phone message that answers "do I need to tune in?".

With `digest.max_chars` set (the tick that sends it is the quiet mode's), the Owner's phone message is a single
line of at most that many characters, first word the verdict:

    TUNE IN — inbox #3 Deploy gate is open · rig 4/14 busy
    OK · 4/14 busy · 9 closed · K2–K7 4.2/slip (+0.1) · judge 06:00

Pure functions over local state only — never a model call, never a network call, never member data:

  verdict(rig, now)                              -> ("TUNE IN"|"OK", reasons)
  format_message(word, reasons, facts, max_chars) -> the one line, `max_chars` characters at most
  facts_for(rig, now, judge)                      -> the `facts` the OK line reports

`reasons` is the list of triggers that hold, in priority order; each is a dict with an `id` (the
sorted ids are the signature the immediate TUNE IN dedupes on) and the `text` the message shows.
The first one names the reason in the message.

The triggers (`digest.py`'s full digest stays as `digest/<date>_<HHMM>.md`, never sent):

  inbox   an Owner inbox item is open (steward/INBOX.md, lib/steward.py inbox_items)
  halted  a row in ROUTE_A or HALTED
  idle    the rig sat idle more than 30 min while unfinished, unparked rows were left — decided by
          the Steward's own "rig at rest" logic (lib/steward.py rest_state), never a copy of it
  phase   a phase is resting (lib/phases.py)
  spend   an executor spend hold is open (lib/spend.py hold_lines)
  page    a page of class pii or secret in the last 24 h with no Owner answer
  alert   a non-empty file matching `digest.alert_glob` — a deploy or outage alert; WS7 points it at
          its health-alert files, the framework names no project path
  judge   the newest file matching `digest.judge_glob` holds a line `TRAJECTORY: RED` (the L2 judge's
          verdict, reproduced as `TRAJECTORY: GREEN|AMBER|RED — <to Mon 9 Nov>`)

Every trigger is wrapped: one that cannot be read is "no signal", never a broken engine tick — this
module is merged into a live framework (`engine.self_update`), so it may not throw on a rig it does
not recognise.

Config keys read here (all optional; absent = that trigger is off and the OK segment is omitted):

  digest.alert_glob        glob; relative paths resolve against the rig's workspace
  digest.judge_glob        glob, same anchor; the newest match is the judge's report
  digest.scorecard_file    the scorecard history TSV the OK line's K2–K7 trend comes from
  digest.scorecard_column  the column of it that the trend reports

No project's paths, thresholds or numbers live in this file: the caller supplies them.
"""
from __future__ import annotations

import glob
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MAX_TITLE = 40                  # a page/inbox title is cut here before it can reach a phone
IDLE_MINUTES = 30               # Owner ruling: "the rig idle > 30 min with work left"
PAGE_WINDOW = 86400             # "a page of class pii or secret in the last 24 h"
PAGE_CLASSES = ("pii", "secret")
# the phases a page can be answered from (lib/telegram_bot.py ELIGIBLE): once the row left them the
# answer has been applied, so the page is no longer waiting for the Owner
WAITING = ("route_a", "blocked", "halted")

EMAIL_RE = re.compile(r"\S+@\S+")
DIGITS_RE = re.compile(r"\d{6,}")


# -- no member data ------------------------------------------------------------------------------
def scrub(text: Any) -> str:
    """A token that is an e-mail address, or carries 6+ consecutive digits, becomes `…` (an Owner ruling)."""
    out = []
    for tok in str(text).split():
        if EMAIL_RE.fullmatch(tok) or DIGITS_RE.search(tok):
            out.append("…")
        else:
            out.append(tok)
    return " ".join(out)


def cut(text: Any, n: int = MAX_TITLE) -> str:
    """A title, scrubbed and cut at `n` characters (an ellipsis counts in the n)."""
    s = scrub(text)
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


# -- config -------------------------------------------------------------------------------------
def _dcfg(cfg) -> Dict[str, Any]:
    d = (cfg.data or {}).get("digest") or {}
    return d if isinstance(d, dict) else {}


def _anchor(cfg, pattern: Any) -> str:
    """A configured path: absolute as given, else relative to the rig's workspace."""
    p = os.path.expanduser(str(pattern or ""))
    return p if os.path.isabs(p) else str(Path(cfg.workspace) / p)


# -- the triggers: each takes the run context, returns a reason dict or None ---------------------
def _t_inbox(ctx) -> Optional[Dict[str, Any]]:
    import steward
    items = steward.inbox_items(ctx["cfg"])
    if not items:
        return None
    it = items[0]
    title = cut(it.get("title", ""))
    k = int(it.get("k", 0) or 0)
    return {"id": "inbox", "k": k, "count": len(items), "title": title,
            "text": f"inbox #{k} {title}".rstrip()}


def _t_halted(ctx) -> Optional[Dict[str, Any]]:
    ids = [r.id for r in ctx["rows"] if ctx["st"].phase(r.id) in ("route_a", "halted")]
    if not ids:
        return None
    return {"id": "halted", "rows": ids, "text": f"{len(ids)} halted ({', '.join(ids[:3])})"}


def _t_idle(ctx) -> Optional[Dict[str, Any]]:
    """Reuses the Steward's own "work left" decision; only its start time is read here."""
    import steward
    from rows import load_rows
    cfg, now = ctx["cfg"], ctx["now"]
    rows, _ = load_rows(cfg, include_archived=False)
    try:
        notes = json.loads((cfg.state / "sched.json").read_text())
    except Exception:
        notes = {}
    left = steward.rest_state(ctx["rig"], rows, notes)
    if not left:
        return None
    waits = getattr(steward, "_waits", None)
    started = 0.0
    if waits is not None:
        try:
            started = float((waits(cfg) or {}).get("rest", 0) or 0)
        except Exception:
            started = 0.0
    if not started or now - started <= IDLE_MINUTES * 60:
        return None                 # at rest, but not for long enough to be worth a TUNE IN
    return {"id": "idle", "text": f"idle {int((now - started) // 60)} min, work left"}


def _t_phase(ctx) -> Optional[Dict[str, Any]]:
    import phases
    rec = phases.load(ctx["cfg"]) or {}
    resting = sorted(pid for pid, ph in rec.items() if str((ph or {}).get("state", "")) == "rest")
    if not resting:
        return None
    return {"id": "phase", "phases": resting, "text": f"phase {', '.join(resting)} resting"}


def _t_spend(ctx) -> Optional[Dict[str, Any]]:
    import spend
    if not spend.hold_lines(ctx["cfg"]):
        return None
    return {"id": "spend", "text": "spend hold"}


def _answered(cfg, st, rec: Dict[str, Any]) -> bool:
    """The Owner's answer for the page's row is on disk at/after the page (lib/telegram_bot.py writes
    ANSWER_<row>.json / INBOX_ANSWER_<k>.json), or the row has left the phases an answer comes from."""
    row = str(rec.get("row", "") or "")
    ep = float(rec.get("epoch", 0) or 0)
    name, rid = "", row
    if row.startswith("inbox:") and row[len("inbox:"):].isdigit():
        name, rid = f"INBOX_ANSWER_{row[len('inbox:'):]}.json", ""
    elif row:
        name = f"ANSWER_{row}.json"
    if name:
        try:
            if float(json.loads((cfg.control / name).read_text()).get("epoch", 0) or 0) >= ep:
                return True
        except Exception:
            pass                    # no answer file yet (or unreadable): fall through to the row's phase
    if not rid or not re.fullmatch(r"[^\s/]+", rid):
        return False                # a page with no row of its own: nothing an answer could resolve
    try:
        return st.phase(rid) not in WAITING
    except Exception:
        return False


def _t_page(ctx) -> Optional[Dict[str, Any]]:
    cfg, now = ctx["cfg"], ctx["now"]
    try:
        lines = (cfg.state / "notify.jsonl").read_text().splitlines()
    except FileNotFoundError:
        return None
    for line in reversed(lines):    # newest first: one unanswered page is enough to tune in
        try:
            rec = json.loads(line)
        except Exception:
            continue
        cls = str(rec.get("page_class", "") or "").lower()
        if cls not in PAGE_CLASSES:
            continue
        if now - float(rec.get("epoch", 0) or 0) > PAGE_WINDOW:
            continue
        if _answered(cfg, ctx["st"], rec):
            continue
        return {"id": "page", "klass": cls, "text": f"{cls} page unanswered"}
    return None


def _t_alert(ctx) -> Optional[Dict[str, Any]]:
    pattern = _dcfg(ctx["cfg"]).get("alert_glob")
    if not pattern:
        return None
    hits = [p for p in glob.glob(_anchor(ctx["cfg"], pattern)) if os.path.isfile(p) and os.path.getsize(p) > 0]
    if not hits:
        return None
    return {"id": "alert", "files": len(hits), "text": "deploy or outage alert"}


def _t_judge(ctx) -> Optional[Dict[str, Any]]:
    pattern = _dcfg(ctx["cfg"]).get("judge_glob")
    if not pattern:
        return None
    hits = [p for p in glob.glob(_anchor(ctx["cfg"], pattern)) if os.path.isfile(p)]
    if not hits:
        return None
    newest = max(hits, key=lambda p: os.path.getmtime(p))
    for line in Path(newest).read_text(errors="replace").splitlines():
        if line.strip().startswith("TRAJECTORY: RED"):
            return {"id": "judge", "file": os.path.basename(newest), "text": "judge RED"}
    return None


TRIGGERS: Tuple[Tuple[str, Any], ...] = (
    ("inbox", _t_inbox),
    ("halted", _t_halted),
    ("idle", _t_idle),
    ("phase", _t_phase),
    ("spend", _t_spend),
    ("page", _t_page),
    ("alert", _t_alert),
    ("judge", _t_judge),
)


# -- the verdict ---------------------------------------------------------------------------------
def verdict(rig, now: Optional[float] = None) -> Tuple[str, List[Dict[str, Any]]]:
    """("TUNE IN", the triggers that hold) or ("OK", []). Local state only; never raises on a
    trigger it cannot read — that trigger is simply no signal."""
    cfg = rig.cfg
    ctx: Dict[str, Any] = {"cfg": cfg, "rig": rig, "st": rig.st,
                           "now": time.time() if now is None else float(now), "rows": []}
    try:
        from rows import load_rows
        ctx["rows"], _ = load_rows(cfg, include_archived=False)
    except Exception:
        ctx["rows"] = []
    reasons: List[Dict[str, Any]] = []
    for _id, fn in TRIGGERS:
        try:
            r = fn(ctx)
        except Exception:
            r = None
        if r:
            reasons.append(r)
    return ("TUNE IN" if reasons else "OK"), reasons


# -- the facts the OK line reports ---------------------------------------------------------------
def _scorecard(cfg, d: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """-> (the last line's value in digest.scorecard_column, its delta against the line before).
    Absent (or NA: an absent cell is NA, never 0) while the segment is omitted."""
    path, col = str(d.get("scorecard_file") or ""), str(d.get("scorecard_column") or "")
    if not path or not col:
        return None, None
    try:
        lines = [ln for ln in Path(_anchor(cfg, path)).read_text(errors="replace").splitlines() if ln.strip()]
    except Exception:
        return None, None
    if len(lines) < 2:
        return None, None
    head = lines[0].split("\t")
    if col not in head:
        return None, None

    def cell(line: str) -> Optional[float]:
        cells = line.split("\t")
        i = head.index(col)
        if i >= len(cells):
            return None
        try:
            return float(cells[i])
        except (TypeError, ValueError):
            return None

    last, prev = cell(lines[-1]), cell(lines[-2])
    if last is None:
        return None, None
    return f"{last:g}", (f"{last - prev:+g}" if prev is not None else None)


def facts_for(rig, judge: str = "") -> Dict[str, Any]:
    """The measured facts: local state only (no model, no network).

    busy n/N is rows running / rows still open; closed is rows accepted; k/d is the scorecard column's
    last value and its delta; judge is the next judge slot — the caller supplies it, because the
    framework names no judge clock of its own.
    """
    cfg = rig.cfg
    facts: Dict[str, Any] = {"judge": str(judge or "")}
    try:
        from rows import load_rows
        rows, _ = load_rows(cfg, include_archived=False)
    except Exception:
        rows = []
    accepted = busy_open = 0
    for r in rows:
        try:
            ph = rig.st.phase(r.id)
        except Exception:
            continue
        if ph == "accepted":
            accepted += 1
        elif ph not in ("parked", "spend_wait"):    # a named carry is not work left
            busy_open += 1
    try:
        running = len(list(rig.inflight()))
    except Exception:
        running = 0
    facts.update(closed=accepted, total=busy_open, busy=running)
    facts["k"], facts["d"] = _scorecard(cfg, _dcfg(cfg))
    return facts


# -- the message ---------------------------------------------------------------------------------
def format_message(word: str, reasons: Optional[List[Dict[str, Any]]], facts: Optional[Dict[str, Any]],
                   max_chars: int = 0) -> str:
    """One line, the verdict word first, at most `max_chars` characters (hard-cut with `…`)."""
    facts = facts or {}
    busy = f"{int(facts.get('busy', 0) or 0)}/{int(facts.get('total', 0) or 0)} busy"
    if str(word).upper().startswith("TUNE"):
        why = next((str(r.get("text", "")) for r in (reasons or []) if r.get("text")), "") or "see the digest"
        parts = [f"TUNE IN — {why}", f"rig {busy}"]
    else:
        parts = [f"OK · {busy}", f"{int(facts.get('closed', 0) or 0)} closed"]
        k, d = facts.get("k"), facts.get("d")
        if k not in (None, ""):
            parts.append(f"K2–K7 {k}/slip" + (f" ({d})" if d not in (None, "") else ""))
        if facts.get("judge"):
            parts.append(f"judge {facts['judge']}")
    text = scrub(" · ".join(parts))
    n = int(max_chars or 0)
    if n > 0 and len(text) > n:
        text = text[: n - 1].rstrip() + "…" if n > 1 else "…"
    return text
