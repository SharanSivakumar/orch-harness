#!/usr/bin/env python3
"""The Owner's digest (v3): what happened since the last one, on the Owner's schedule.

`digest.times: ["08:00", "18:00"]` sends one digest per slot per day (as an ordinary
Telegram message — never a page) and writes the full text to
<instance>/digest/<YYYY-MM-DD>_<HHMM>.md. `orch digest [--send] [--since <epoch>]`
renders (and sends) one by hand.

What it reports, measured from state (never estimated):
  * rows accepted, parked (with the reason), halted or still open;
  * Steward incidents opened/closed and every Steward act with its revert;
  * Steward rulings (provisional) and the open Owner inbox (wall items);
  * HIGH first: class P rulings and panel outcomes (lib/panel.py, an Owner ruling);
  * executor health (breakers opened, open now);
  * executor fallback (lib/fallback.py): rows moved off a rate-limited executor, restores, executors in fallback now;
  * hours the rig sat idle while work was left (state/steward/rest.json);
  * human touches: operator commands seen in attempts.jsonl (reset/assign/approve/dispatch
    without a Steward or rearm author) — the target is 0;
  * spend against caps, when the spend governor is present (lib/spend.py);
  * queues edited outside `orch row add` (lib/rowadd.py, guard.queue_watch) and rows it added;
  * Steward acts the Owner reverted (lib/revert.py), each also a human touch.

Short mode (opt-in): when `digest.max_chars` is set the phone gets the one-line verdict of
lib/digest_short.py instead of that text.

  * every slot in `digest.times` still writes `digest/<date>_<HHMM>.md`, so the detail is on disk, but
    only a heartbeat slot (`digest.heartbeat`, default 08:00 and 20:00) sends it;
  * with `digest.quiet: false` every slot sends the short message, not only the heartbeats;
  * a `TUNE IN` goes out at once — evaluated at most once per 120 s of engine tick — when the
    signature of its reason ids differs from the last one sent; the same signature again is sent only
    at the next heartbeat, and an `OK` clears it so the trigger may fire at once again;
  * after a heartbeat, the `## TLDR` block (3 lines) of the newest `digest.judge_glob` match is a
    second message, once per newer judge report (`_tldr_mtime`).

Silence between heartbeats means nothing needs the Owner. Every message is at most `max_chars`
characters and scrubbed (lib/digest_short.py), an ordinary Telegram message — never a page (BASE §6).
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _jl(path: Path) -> List[Dict[str, Any]]:
    out = []
    try:
        for line in path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    except FileNotFoundError:
        pass
    return out


def human_touches(events: List[Dict[str, Any]]) -> List[str]:
    out = []
    for e in events:
        ev = e.get("event")
        by = str(e.get("by", "") or "")
        if ev == "reset" and not by:
            out.append(f"reset {e.get('id')}")
        elif ev in ("assign", "approve") and not by:
            out.append(f"{ev} {e.get('id')}")
        elif ev == "dispatch" and e.get("manual"):
            out.append(f"dispatch {e.get('id')}")
        elif ev == "round_start" and not by:
            out.append(f"round start {str(e.get('id', '')).replace('round:', '')}")
        elif ev == "park" and by == "owner":
            out.append(f"park {e.get('id')}")
        elif ev == "unpark" and by == "owner":
            out.append(f"unpark {e.get('id')}")
        elif ev == "steward_revert" and e.get("ok"):
            out.append(f"revert #{e.get('k')}")
        elif ev == "spend_answer":          # the one page's answer: money is the Owner's by design
            out.append(f"spend {e.get('req')} {e.get('letter')}")
        elif ev == "spend_caps_approved":
            out.append("spend caps approve")
        elif ev in ("phase_open", "phase_rest", "phase_close", "phase_approve", "phase_off") and by == "owner":
            out.append(f"phase {ev[6:]} {e.get('phase', '')}".rstrip())    # opening a phase is the Owner's by design
    return out


def render(rig, since: float) -> str:
    cfg, st = rig.cfg, rig.st
    import steward
    ev = [e for e in st.events() if float(e.get("epoch", 0) or 0) >= since]
    acc = [e["id"] for e in ev if e.get("event") == "accept"]
    parked = [e for e in ev if e.get("event") == "park"]
    opened = [e for e in ev if e.get("event") == "incident_open"]
    closed = [e for e in ev if e.get("event") == "incident_close"]
    acts = [a for a in _jl(cfg.state / "steward" / "log.jsonl") if float(a.get("epoch", 0) or 0) >= since]
    rulings = [r for r in _jl(cfg.state / "steward" / "rulings.jsonl") if float(r.get("epoch", 0) or 0) >= since]
    notes = [n for n in _jl(cfg.state / "steward" / "notes.jsonl")
             if time.mktime(time.strptime(n.get("ts", "1970-01-01 00:00:00"), "%Y-%m-%d %H:%M:%S")) >= since]
    inbox = steward.inbox_items(cfg)
    touches = human_touches(ev)
    breaker_open = [e for e in ev if e.get("event") == "breaker_open"]
    try:
        import health
        hl = health.Health(rig).summary_lines()
    except Exception:
        hl = []
    rest = {}
    try:
        rest = json.loads((cfg.state / "steward" / "rest.json").read_text()).get("by_day", {})
    except Exception:
        pass
    day0 = time.strftime("%F", time.localtime(since))
    idle_s = sum(v for d, v in rest.items() if d >= day0)
    from rows import load_rows
    rows, _ = load_rows(cfg, include_archived=False)
    phases: Dict[str, List[str]] = {}
    for r in rows:
        ph = st.phase(r.id) or "pending"
        phases.setdefault(ph, []).append(r.id)
    win = f"{time.strftime('%F %H:%M', time.localtime(since))} → {time.strftime('%F %H:%M')}"
    L = [f"# {cfg.name} — digest {win}", ""]
    L.append(f"**Accepted:** {len(acc)}" + (f" — {', '.join(acc[:25])}{' …' if len(acc) > 25 else ''}" if acc else ""))
    open_counts = ", ".join(f"{k} {len(v)}" for k, v in sorted(phases.items()) if k != "accepted")
    L.append(f"**Now:** {open_counts or 'every row accepted'}")
    if phases.get("parked"):
        L.append("**Parked (named carries):** " + ", ".join(
            f"{rid} ({str(st.result(rid).get('park_reason', ''))[:80]})" for rid in phases["parked"][:15]))
    L.append(f"**Idle while work was left:** {idle_s / 3600:.1f} h · **human touches:** {len(touches)}"
             + (f" ({', '.join(touches[:10])})" if touches else ""))
    added = [e for e in ev if e.get("event") == "row_add"]
    if added:
        L.append(f"**Rows added (orch row add):** {len(added)} — " + ", ".join(
            f"{e.get('id')} by {e.get('by')}" for e in added[:15]) + (" …" if len(added) > 15 else ""))
    L.append(f"**Steward:** {len(opened)} incident(s) opened, {len(closed)} closed, {len(acts)} act(s), "
             f"{len(rulings)} provisional ruling(s)")
    try:
        import spend
        L += spend.digest_lines(rig, since)
    except Exception:
        pass
    if hl or breaker_open:
        L.append(f"**Executor health:** {len(breaker_open)} breaker opening(s)" + (f"; open now: {'; '.join(hl)}" if hl else ""))
    high = [r for r in rulings if str(r.get("class", "")).upper() == "P"]
    panel_ev = [e for e in ev if e.get("event") in ("panel_confirm", "panel_object")]
    if high or panel_ev:
        # Owner ruling: class P (new constructs, frozen schema/vocabulary changes, ADRs) is decided
        # provisionally by the panel and flagged HIGH; work builds on it until the Owner reverts it
        L += ["", "## HIGH — panel (class P) decisions: review these first", ""]
        for r in high[:20]:
            pn = r.get("panel") or {}
            L.append(f"- **{r['id']}** [P] {r.get('title')} — decider {pn.get('decider', '?')}, falsifier "
                     f"{pn.get('falsifier', '?')} confirmed · revert: `{r.get('revert')}`")
        for e in panel_ev[-20:]:
            what = (f"CONFIRMED, {e.get('executed')} staged action(s) executed"
                    + (" — one REFUSED, the rest held" if e.get("refused") else "")
                    if e["event"] == "panel_confirm" else f"OBJECTED ({e.get('verdict')}), nothing executed")
            L.append(f"- {e.get('id')}: {e.get('session')} {what} — {str(e.get('summary', ''))[:140]}")
    try:
        import phases as phasesmod
        L += phasesmod.digest_lines(cfg, ev)
    except Exception as e:
        L += ["", f"(phases: digest section failed — {type(e).__name__}: {e})"]
    try:
        import courseloop
        L += courseloop.digest_lines(cfg, ev)
    except Exception as e:
        L += ["", f"(course loops: digest section failed — {type(e).__name__}: {e})"]
    try:
        import rowadd
        L += rowadd.digest_lines(cfg, ev)
    except Exception as e:
        L += ["", f"(queue watch: digest section failed — {type(e).__name__}: {e})"]
    try:
        import fallback
        L += fallback.digest_lines(cfg, ev)
    except Exception as e:
        L += ["", f"(executor fallback: digest section failed — {type(e).__name__}: {e})"]
    reverts = [e for e in ev if e.get("event") in ("steward_revert", "steward_revert_refused")]
    if reverts:
        L += ["", "## Reverted by the Owner (orch revert / Telegram revert)", ""]
        for e in reverts[-20:]:
            if e["event"] == "steward_revert_refused":
                L.append(f"- #{e.get('k')} REFUSED (a forged or unproven revert request): {str(e.get('detail', ''))[:140]}")
            else:
                L.append(f"- #{e.get('k')} {e.get('action')} {e.get('target', '')} via {e.get('via')}: "
                         f"{'done' if e.get('ok') else 'FAILED'} — `{e.get('revert', '')}`")
    if inbox:
        L += ["", f"## Your inbox — {len(inbox)} open (nothing here paged you)", ""]
        for it in inbox[:20]:
            L.append(f"- **{it['k']}. {it['title']}** (row {it.get('row') or '-'}, {it['ts']}) — steward/INBOX.md")
    if rulings:
        L += ["", "## Steward rulings (provisional — revert any)", ""]
        for r in rulings[:20]:
            L.append(f"- {r['id']} [{r.get('class')}] {r.get('title')} — revert: `{r.get('revert')}`")
    if acts:
        L += ["", "## Steward acts (newest last; `orch revert <#>` undoes one)", ""]
        for a in acts[-30:]:
            L.append(f"- #{a['k']} {a['ts'][11:16]} incident {a.get('incident')} {a['action']} {a.get('target', '')} — "
                     f"{str(a.get('why', ''))[:120]} · revert: `{a.get('revert', '')}`")
    if closed:
        L += ["", "## Incidents closed", ""]
        for e in closed[-20:]:
            L.append(f"- #{e.get('n')} {e.get('outcome')}: {str(e.get('why', ''))[:160]}")
    if notes:
        L += ["", "## Notes from the Steward", ""] + [f"- {n['ts'][11:16]} {n['text'][:200]}" for n in notes[-10:]]
    return "\n".join(L) + "\n"


def phone_text(full: str, limit: int = 3500) -> str:
    """The Telegram copy: the summary lines plus as much of the rest as fits."""
    text = re.sub(r"\*\*", "", full)
    return text if len(text) <= limit else text[:limit].rsplit("\n", 1)[0] + "\n… (full digest in digest/)"


def write_and_send(rig, since: float, send: bool, slot: str = "", now: float | None = None) -> Path:
    cfg = rig.cfg
    now = time.time() if now is None else float(now)
    d = cfg.instance / "digest"
    d.mkdir(exist_ok=True)
    text = render(rig, since)
    when = time.strftime("%F", time.localtime(now))
    hm = (slot or time.strftime("%H:%M", time.localtime(now))).replace(":", "")
    f = d / f"{when}_{hm}.md"
    f.write_text(text)
    keep = int((cfg.data.get("digest") or {}).get("keep_days", 30))
    for old in d.glob("*.md"):
        if now - old.stat().st_mtime > keep * 86400:
            old.unlink(missing_ok=True)
    if send:
        push(cfg, phone_text(text))
    rig.st.event("digest", "digest", file=f.name, sent=send)
    return f


# -- short mode (opt-in) ----------------------------------------------------------------
HEARTBEAT = ("08:00", "20:00")    # digest.heartbeat's default: the verdict twice a day
TUNEIN_EVERY_S = 120              # the immediate verdict is evaluated at most once per this many seconds
TLDR_LINES = 3                    # Owner ruling: the judge's TLDR block, as a second message


def push(cfg, body: str, title: str = "digest") -> None:
    """One ordinary Telegram message — `--force`, never a page (BASE §6 lists what may page)."""
    subprocess.Popen([sys.executable, str(Path(__file__).resolve().parent / "telegram_bot.py"), "push", "--title",
                      title, "--body", body, "--force"], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, env=dict(os.environ, ORCH_INSTANCE=str(cfg.instance)))


def _dcfg(cfg) -> Dict[str, Any]:
    d = (cfg.data or {}).get("digest") or {}
    return d if isinstance(d, dict) else {}


def _load(f: Path) -> Dict[str, Any]:
    """state/digest.json: the slots already sent today, the last epoch, and the short-mode marks."""
    try:
        v = json.loads(f.read_text())
    except Exception:
        return {}
    return v if isinstance(v, dict) else {}


def _hm(now: float) -> str:
    return time.strftime("%H:%M", time.localtime(now))


def _anchor(cfg, pattern: Any) -> str:
    """A configured path: absolute as given, else relative to the rig's workspace (as lib/digest_short.py)."""
    p = os.path.expanduser(str(pattern or ""))
    return p if os.path.isabs(p) else str(Path(cfg.workspace) / p)


def _sig(reasons: List[Dict[str, Any]]) -> str:
    """The identity of a TUNE IN: sha1 of its sorted reason ids."""
    return hashlib.sha1(",".join(sorted(str(r.get("id", "")) for r in reasons)).encode()).hexdigest()


def _note_sig(sent: Dict[str, Any], word: str, reasons: List[Dict[str, Any]]) -> None:
    """A TUNE IN remembers its signature; an OK after it clears it, so a trigger may fire at once again."""
    if str(word).upper().startswith("TUNE"):
        sent["_tunein_sig"] = _sig(reasons)
    else:
        sent.pop("_tunein_sig", None)


def short_message(rig, max_chars: int, word: str, reasons: List[Dict[str, Any]],
                  heartbeat: bool = False) -> str:
    """Send the one-line verdict; returns the body it sent (≤ max_chars, scrubbed by lib/digest_short.py)."""
    import digest_short
    body = digest_short.format_message(word, reasons, digest_short.facts_for(rig), max_chars)
    push(rig.cfg, body)
    rig.st.event("digest", "short", word=word, chars=len(body), heartbeat=heartbeat)
    return body


def tldr_lines(path: Path) -> List[str]:
    """The up-to-3 lines under `## TLDR` in a judge report (none when it has no such block)."""
    try:
        lines = path.read_text(errors="replace").splitlines()
    except Exception:
        return []
    out: List[str] = []
    inside = False
    for ln in lines:
        if not inside:
            inside = ln.strip().lower() == "## tldr"
            continue
        if ln.strip().startswith("#") or (not ln.strip() and out):
            break
        if ln.strip():
            out.append(ln.strip())
            if len(out) >= TLDR_LINES:
                break
    return out


def send_tldr(rig, d: Dict[str, Any], max_chars: int, sent: Dict[str, Any]) -> bool:
    """After a heartbeat: the judge's TLDR as a second message, once per newer judge report."""
    pattern = d.get("judge_glob")
    if not pattern:
        return False
    hits = [p for p in glob.glob(_anchor(rig.cfg, pattern)) if os.path.isfile(p)]
    if not hits:
        return False
    newest = max(hits, key=os.path.getmtime)
    try:
        mtime = float(os.path.getmtime(newest))
    except OSError:
        return False
    if mtime <= float(sent.get("_tldr_mtime") or 0):
        return False
    lines = tldr_lines(Path(newest))
    if not lines:
        return False
    import digest_short
    text = "\n".join(digest_short.scrub(ln) for ln in lines)
    n = int(max_chars or 0)
    push(rig.cfg, text if n <= 0 or len(text) <= n else text[: n - 1].rstrip() + "…")
    rig.st.event("digest", "short_tldr", chars=len(text), file=os.path.basename(newest))
    sent["_tldr_mtime"] = mtime
    return True


def _tick_full(rig, times: List[str], now: float) -> None:
    """No `digest.max_chars`: today's behaviour, byte for byte — one full digest per slot, sent."""
    cfg = rig.cfg
    f = cfg.state / "digest.json"
    sent = _load(f)
    now_hm, today = _hm(now), time.strftime("%F", time.localtime(now))
    for slot in sorted(times):
        if now_hm >= slot and sent.get(slot) != today:
            since = float(sent.get("_last_epoch", now - 86400))
            write_and_send(rig, since, True, slot, now=now)
            sent[slot] = today
            sent["_last_epoch"] = now
            f.write_text(json.dumps(sent, sort_keys=True))
            break


def _tick_short(rig, times: List[str], d: Dict[str, Any], max_chars: int, now: float) -> None:
    """`digest.max_chars` set: the full digest to disk, the short one to the phone."""
    cfg = rig.cfg
    quiet = bool(d.get("quiet"))
    beat = [str(t) for t in (d.get("heartbeat") if d.get("heartbeat") is not None else HEARTBEAT)]
    f = cfg.state / "digest.json"
    sent = _load(f)
    now_hm, today = _hm(now), time.strftime("%F", time.localtime(now))
    # a heartbeat slot that `digest.times` does not name still fires: times says where the detail is
    # written, heartbeat says when the phone hears about it (Owner ruling: OK at 08:00 and 20:00)
    for slot in sorted(set(times) | set(beat)):
        if not (now_hm >= slot and sent.get(slot) != today):
            continue
        since = float(sent.get("_last_epoch", now - 86400))
        write_and_send(rig, since, False, slot, now=now)        # the detail is always on disk
        sent[slot] = today
        sent["_last_epoch"] = now
        if slot in beat or not quiet:
            import digest_short
            word, reasons = digest_short.verdict(rig, now)
            short_message(rig, max_chars, word, reasons, heartbeat=slot in beat)
            _note_sig(sent, word, reasons)
            if slot in beat:
                send_tldr(rig, d, max_chars, sent)
        break
    _immediate(rig, d, max_chars, now, sent)
    f.write_text(json.dumps(sent, sort_keys=True))


def _immediate(rig, d: Dict[str, Any], max_chars: int, now: float, sent: Dict[str, Any]) -> None:
    """A new TUNE IN at once; the same signature again only at the next heartbeat."""
    last = float(sent.get("_tunein_at") or 0)
    if last and now - last < TUNEIN_EVERY_S:
        return
    sent["_tunein_at"] = now
    import digest_short
    word, reasons = digest_short.verdict(rig, now)
    if str(word).upper().startswith("TUNE"):
        if _sig(reasons) != sent.get("_tunein_sig"):
            short_message(rig, max_chars, word, reasons)
            sent["_tunein_sig"] = _sig(reasons)
    else:
        sent.pop("_tunein_sig", None)        # an OK after a TUNE IN clears the signature


def tick(rig, now: float | None = None) -> None:
    cfg = rig.cfg
    now = time.time() if now is None else float(now)
    d = _dcfg(cfg)
    times = [str(t) for t in d.get("times") or []]
    if not times:
        return
    max_chars = int(d.get("max_chars") or 0)
    if max_chars <= 0:
        _tick_full(rig, times, now)
    else:
        _tick_short(rig, times, d, max_chars, now)


def main(argv: List[str]) -> int:
    from config_parser import load
    from engine import Rig
    rig = Rig(load())
    since = time.time() - 86400
    if "--since" in argv:
        since = float(argv[argv.index("--since") + 1])
    f = write_and_send(rig, since, "--send" in argv)
    print(f.read_text())
    print(f"(written {f})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
