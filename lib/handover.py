#!/usr/bin/env python3
"""Planned hand-over: a long row's session ends on purpose and a fresh one continues it (v4).

A build may run for many hours with one owner session; a session that lives on CLI compaction degrades, so it
ends on purpose and a fresh session takes the same row, branch and worktree. Without this, a session that exits
is a dead window (retiered once, then halted).

    orch handover <id> "reason"       the row's own session (by pane ancestry) or the operator

The command only writes `state/<id>.handover.request`. The engine (a tick phase before the monitor, and the
dead-window path, so a session that exits right after asking is never read as dead) closes the window, releases
the row's leases, records a `handover` event and requeues the row `retry` exactly as it does after a host
reboot: attempt + 1, never charged (no retier, no unblock count, no halt, no page). The next work order carries a
"Continue" section naming the row's state file (queue extra `state=<file>`, else `handover.state_file`, relative
to the plan folder) when the previous attempt ended by hand-over or interruption. The framework never reads it.

Config (rig `handover:`, per round in round.yaml `handover:`): `max` hand-overs per row (0 = refused, the
default), `state_file` (default '': none named).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


def policy(cfg, lane: str) -> Dict[str, Any]:
    import rounds
    try:
        return rounds.round_section(cfg, lane, "handover")
    except Exception:
        return dict(cfg.data.get("handover") or {})


def state_file(cfg, row) -> str:
    """The row's state file, relative to its plan folder ('' = none named)."""
    if row is None:
        return ""
    v = str(row.meta.get("state", "") or "")
    if v:
        return v
    return str(policy(cfg, row.lane).get("state_file", "") or "")


def req_path(cfg, rid: str) -> Path:
    return cfg.state / f"{rid}.handover.request"


def count(st, rid: str) -> int:
    return st.read_int(f"{rid}.handovers", 0)


def validate(rig, rid: str) -> Tuple[bool, str]:
    from rows import find_row
    row = find_row(rig.cfg, rid)
    if row is None:
        return False, f"unknown row '{rid}'"
    mx = int(policy(rig.cfg, row.lane).get("max", 0) or 0)
    if mx <= 0:
        return False, (f"hand-over is off for lane {row.lane} (handover.max 0 — set it in orch.yaml or the "
                       f"round's round.yaml)")
    n = count(rig.st, rid)
    if n >= mx:
        return False, f"{rid} has used its {mx} hand-over(s) (handover.max)"
    d = rig.st.dispatch(rid)
    if not d.get("open"):
        return False, f"{rid} has no live session to hand over"
    if d.get("executor") == "manual":
        return False, f"{rid} is a manual row"
    if rig.st.status(rid)[0] != "NONE":
        return False, f"{rid} already has a claim on file; the claim is judged instead"
    if rig.parked(rid):
        return False, f"{rid} is parked"
    return True, ""


def request(rig, caller: str, rid: str, reason: str) -> Tuple[bool, str]:
    """The CLI side. A session may hand over only its own row; the operator (no caller) any row."""
    if caller and caller != rid:
        return False, f"session {caller} may hand over only its own row, not {rid}"
    ok, why = validate(rig, rid)
    if not ok:
        return False, why
    rec = {"row": rid, "by": caller or "operator", "reason": " ".join(reason.split())[:300],
           "attempt": rig.st.attempt(rid), "epoch": int(time.time()), "ts": time.strftime("%F %T")}
    f = req_path(rig.cfg, rid)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps(rec, indent=1, sort_keys=True))
    os.replace(tmp, f)
    return True, f.name


def pending(cfg, rid: str) -> Optional[Dict[str, Any]]:
    f = req_path(cfg, rid)
    if not f.is_file():
        return None
    try:
        return json.loads(f.read_text())
    except Exception:
        return {"row": rid, "reason": "", "unreadable": True}


def _finish(cfg, rid: str, rec: Dict[str, Any], outcome: str, why: str) -> None:
    rec.update(outcome=outcome, why=why, handled=time.strftime("%F %T"))
    f = req_path(cfg, rid)
    dest = f.with_name(f"{rid}.handover.{int(time.time())}.{outcome}")
    dest.write_text(json.dumps(rec, indent=1, sort_keys=True))
    f.unlink(missing_ok=True)


def handle(rig, rid: str, window_gone: bool = False) -> bool:
    """Act on one pending request. -> True when the row was handed over (the caller stops treating it)."""
    rec = pending(rig.cfg, rid)
    if rec is None:
        return False
    d = rig.st.dispatch(rid)
    if rec.get("unreadable"):
        _finish(rig.cfg, rid, rec, "refused", "unreadable request")
        return False
    if int(rec.get("attempt", -1) or -1) != int(d.get("attempt", 0) or 0):
        _finish(rig.cfg, rid, rec, "refused", "the request belongs to an earlier attempt")
        return False
    ok, why = validate(rig, rid)
    if not ok:
        rig.log(d.get("lane", ""), f"HANDOVER REFUSED {rid} — {why}")
        rig.st.event(rid, "handover_refused", detail=why)
        _finish(rig.cfg, rid, rec, "refused", why)
        return False
    import tmuxio
    if not window_gone:
        w = tmuxio.windows(rig.session).get(rid)
        if w and w.ident == d.get("ident"):
            tmuxio.kill(rig.session, w["wid"], state=rig.cfg.state)
    lane = d.get("lane", "")
    reason = str(rec.get("reason", ""))
    rig.close_session(rid, f"handover — {reason}"[:200])
    d = rig.st.dispatch(rid)
    d["handover"] = True
    rig.st.write_dispatch(rid, d)
    n = count(rig.st, rid) + 1
    rig.st.write_int(f"{rid}.handovers", n)
    rig.st.event(rid, "handover", attempt=d.get("attempt"), by=rec.get("by"), reason=reason, n=n,
                 executor=d.get("executor"))
    rig.requeue(rid, {"phase": "retry", "status_mtime": 0, "why": f"handover: {reason}"}, lane,
                f"handover: {reason}")
    rig.log(lane, f"HANDOVER {rid} attempt {d.get('attempt')} by {rec.get('by')} — {reason} "
                  f"(fresh session next; not charged)")
    _finish(rig.cfg, rid, rec, "done", f"handover {n}")
    return True


def consume(rig) -> None:
    """Engine tick phase (before the monitor): every pending request once."""
    for f in sorted(rig.cfg.state.glob("*.handover.request")):
        rid = f.name[: -len(".handover.request")]
        handle(rig, rid)


def continue_block(cfg, rid: str, attempt: int) -> str:
    """The work order's Continue section: '' unless the previous attempt ended by hand-over or interruption and a
    state file is named."""
    if attempt <= 1:
        return ""
    try:
        from rows import find_row
        from store import Store
        row = find_row(cfg, rid)
        sf = state_file(cfg, row)
        if not sf:
            return ""
        prev = Store(cfg.state).dispatch(rid)       # still the previous attempt's record at render time
        if int(prev.get("attempt", 0) or 0) != attempt - 1:
            return ""
        how = "a planned hand-over" if prev.get("handover") else ("an interruption" if prev.get("interrupted") else "")
        if not how:
            return ""
        plan_dir = (cfg.workspace / row.plan).parent
        try:
            shown = str((plan_dir / sf).relative_to(cfg.root))
        except ValueError:
            shown = str(plan_dir / sf)
        return (f"## Continue — read your state file first\n\nThis is attempt {attempt}. Attempt {attempt - 1} "
                f"ended by {how}, not by a failure. Before anything else read `{shown}` and resume from the "
                f"step it names, on the same branch and worktree. Keep that file current as you go.\n")
    except Exception:
        return ""
