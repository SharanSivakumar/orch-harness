#!/usr/bin/env python3
"""Executor readiness before dispatch.

Why: on a production rig (30 Nov - 1 Dec) nine OpenCode rows were dispatched 23 times onto an executor whose pinned
model's provider had no credential on the host. OpenCode silently ran a free model instead, hit its daily cap, and
the stalled panes were nudged, blocked, parked and dispatched again into the same wall for about 4 h.

Rules:

  * An ADAPTER may answer `ready`: it carries the marker line `# orch-adapter: answers ready` and, run as
    `<adapter> ready <executor>` in the executor's launch environment (lib/config_parser.py --sh and --launch, as
    lib/launch.sh sets it), exits 0 when it can reach the model the row would run, else non-zero with ONE line naming
    the cause class. It never prints, logs or passes a credential value and never opens an auth file.
    An adapter without the marker counts as ready (today's path, unchanged), and so does `manual`.
  * The scheduler asks `check()` before a dispatch. A row whose executor is not ready stays READY with the reason on
    its status line (state/sched.json). One notify per executor and cause, not per row; a cause that clears and comes
    back is notified again.
  * The probe's answer is cached per executor for `executors.ready_cache_secs` (default 300 s), then re-run.
  * An executor with a LIVE session at a recognised usage limit (the engine's `state/<sid>.limited`, written by
    limit_check) is not ready either: no further row is dispatched on it until that limit lifts. Never cached.
  * `executors.ready_probe: false` turns the whole check off (every executor counts as ready: the revert).

State: state/ready.json (engine-written only): {executor: {ok, cause, epoch, notified: [cause, ...]}}.

CLI (rig_start.sh; reads and probes, writes nothing):  python3 ready.py you-first
    one line per executor that has queued rows and is not ready: "<executor> <n> queued row(s) not ready: <cause>".
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

LIB = Path(__file__).resolve().parent
MARK = "# orch-adapter: answers ready"
DEFAULT_CACHE_SECS = 300
DEFAULT_TIMEOUT_SECS = 30

_PROBE = r'''
eval "$(python3 "$1/config_parser.py" --sh)" || { echo "not ready: orch.yaml could not be loaded"; exit 90; }
export $(compgen -v ORCH_)
eval "$(python3 "$1/config_parser.py" --launch "$2")" || { echo "not ready: no launch settings for executor '$2'"; exit 90; }
exec "$ORCH_ADAPTER" ready "${ORCH_ADAPTER_X:-$2}"
'''


def enabled(cfg) -> bool:
    v = cfg.data["executors"].get("ready_probe", True)
    return v is not False and str(v).lower() not in ("false", "0", "no", "off")


def cache_secs(cfg) -> int:
    try:
        return max(0, int(cfg.data["executors"].get("ready_cache_secs", DEFAULT_CACHE_SECS)))
    except (TypeError, ValueError):
        return DEFAULT_CACHE_SECS


def timeout_secs(cfg) -> int:
    try:
        return max(1, int(cfg.data["executors"].get("ready_timeout_secs", DEFAULT_TIMEOUT_SECS)))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECS


def adapter_file(cfg, x: str) -> Path:
    return LIB / "adapters" / f"{cfg.adapter(x)}.sh"


def has_probe(cfg, x: str) -> bool:
    """Does executor x's adapter answer `ready`? Only an adapter that says so is ever run with `ready`: an older
    adapter would take the word for a row id and start a session."""
    if not x or x == "manual":
        return False
    try:
        return any(ln.strip() == MARK for ln in adapter_file(cfg, x).read_text().splitlines()[:60])
    except OSError:
        return False


def probe(cfg, x: str) -> Tuple[bool, str]:
    """Run x's adapter `ready` in x's launch environment. -> (ok, one-line cause). No probe -> (True, '')."""
    if not has_probe(cfg, x):
        return True, ""
    env = {k: v for k, v in os.environ.items() if not k.startswith("ORCH_") or k == "ORCH_TMUX_SOCKET"}
    env["ORCH_INSTANCE"] = str(cfg.instance)
    for k in ("TMUX", "TMUX_PANE"):
        env.pop(k, None)
    try:
        p = subprocess.run(["bash", "-c", _PROBE, "_", str(LIB), x], cwd=str(cfg.root), env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_secs(cfg))
    except subprocess.TimeoutExpired:
        return False, f"the {cfg.adapter(x)} readiness probe timed out after {timeout_secs(cfg)} s"
    except Exception as e:      # the probe could not even start: say so, never guess ready
        return False, f"the {cfg.adapter(x)} readiness probe could not run ({type(e).__name__})"
    line = next((ln.strip() for ln in (p.stdout + "\n" + p.stderr).splitlines() if ln.strip()), "")
    if p.returncode == 0:
        return True, line[:200]
    return False, (line or f"the {cfg.adapter(x)} readiness probe exited {p.returncode}")[:200]


def _load(cfg) -> Dict[str, Dict[str, Any]]:
    try:
        d = json.loads((cfg.state / "ready.json").read_text())
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(cfg, data: Dict[str, Dict[str, Any]]) -> None:
    p = cfg.state / "ready.json"
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.replace(tmp, p)


def limited_sessions(rig, x: str) -> List[str]:
    """Live sessions of executor x whose pane is at a recognised usage limit (engine.limit_check's flag)."""
    out = []
    for sid, d in sorted(rig.inflight().items()):
        if d.get("executor") == x and rig.st.has(f"{sid}.limited"):
            out.append(sid)
    return out


def cached_probe(cfg, x: str, now: Optional[float] = None) -> Tuple[bool, str]:
    """The probe's answer for x, re-run once the cached one is older than ready_cache_secs."""
    now = time.time() if now is None else now
    data = _load(cfg)
    e = data.get(x) or {}
    if e and now - float(e.get("epoch", 0)) < cache_secs(cfg):
        return bool(e.get("ok")), str(e.get("cause", ""))
    ok, cause = probe(cfg, x)
    data = _load(cfg)                      # re-read: never drop what another writer added meanwhile
    data.setdefault(x, {}).update(ok=ok, cause=cause, epoch=int(now))
    _save(cfg, data)
    return ok, cause


def _ready_again(rig, x: str, keep: str = "") -> None:
    """x's earlier not-ready causes (all, or all but `keep`) are over: they may be notified again, and a row held
    again later gets a fresh held_not_ready event (rig_start.sh step 7 reads it)."""
    data = _load(rig.cfg)
    e = data.get(x) or {}
    seen = list(e.get("notified") or [])
    left = [c for c in seen if c == keep]
    if seen != left:
        e["notified"] = left
        _save(rig.cfg, data)
        rig.st.forget(f"notready-{x}-")


def check(rig, x: str) -> Tuple[bool, str]:
    """-> (ready, cause). Not ready: a live session of x at a usage limit, or x's adapter probe says no.
    Notifies once per executor and cause."""
    cfg = rig.cfg
    if not enabled(cfg) or not x or x == "manual":
        return True, ""
    lim = limited_sessions(rig, x)
    if lim:
        ok, cause = False, f"usage limit holds on its live session {lim[0]}" + (
            f" (+{len(lim) - 1} more)" if len(lim) > 1 else "") + "; no new row until it lifts"
    elif not has_probe(cfg, x):
        ok, cause = True, ""
    else:
        ok, cause = cached_probe(cfg, x)
    if ok:
        _ready_again(rig, x)
        return True, ""
    if not lim:
        _ready_again(rig, x, keep=cause)   # a lifted limit (or a changed cause) is over even while x stays not ready
    data = _load(cfg)
    e = data.setdefault(x, {})
    key = "usage limit holds" if lim else cause      # one notify per limit episode, not per session id
    seen = list(e.get("notified") or [])
    if key not in seen:
        seen.append(key)
        e["notified"] = seen
        _save(cfg, data)
        rig.st.engine_log(f"executor {x} NOT READY: {cause} — its rows wait READY")
        rig.notify("normal", f"{cfg.name}: executor {x} not ready", f"{cause}. Its rows stay READY until it is.")
    return False, cause


def queued(cfg) -> Dict[str, List[str]]:
    """{executor: [row ids]} of rows that would dispatch on it: in a queue, not archived, dispatchable phase,
    no live session. A session cut off by a reboot or tmux restart (the engine's own `interrupted` test; every row
    live at a rig halt) counts as queued unless parked: the engine re-dispatches it. The executor is resolved as the
    engine resolves it (override > queue column; fallback)."""
    from engine import DISPATCHABLE, Engine, Rig
    from rows import load_rows
    rig = Rig(cfg)                                  # read side only; Engine() is never built here
    rows, _ = load_rows(cfg)
    live = rig.inflight()
    out: Dict[str, List[str]] = {}
    for r in rows:
        if r.archived or r.problems or rig.st.phase(r.id) not in DISPATCHABLE:
            continue
        if r.id in live and (not Engine.interrupted(rig, live[r.id]) or rig.parked(r.id)):
            continue
        x, prob = rig.resolve_exec(r)
        if prob or not x:
            continue
        out.setdefault(x, []).append(r.id)
    return out


def you_first(cfg) -> List[str]:
    """Lines for rig_start.sh: each executor that has queued rows and is not ready (probe run fresh, nothing
    written)."""
    if not enabled(cfg):
        return []
    lines = []
    for x, ids in sorted(queued(cfg).items()):
        if not has_probe(cfg, x):
            continue
        ok, cause = probe(cfg, x)
        if not ok:
            lines.append(f"executor {x}: {len(ids)} queued row(s) not ready: {cause}")
    return lines


def main(argv: List[str]) -> int:
    from config_parser import load
    if argv[:1] == ["you-first"]:
        for ln in you_first(load()):
            print(ln)
        return 0
    if argv[:1] == ["probe"] and len(argv) == 2:
        ok, cause = probe(load(), argv[1])
        print(("READY " if ok else "NOT_READY ") + argv[1] + (f": {cause}" if cause else ""))
        return 0 if ok else 1
    print("usage: ready.py you-first | probe <executor>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
