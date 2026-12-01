#!/usr/bin/env python3
"""Read-only, deterministic quick-peek monitor for an orchestration instance.

The monitor has no control surface: it never writes state, sends tmux keys,
connects to a database or network service, or calls a model. It reconciles the
same Resolver snapshot used by status/dashboard and renders it once or once per
second until Ctrl-C. Cards: header bar, RUNNING (lane, row, state, executor,
model, uptime, live status/idle, attempt, held leases, task), NEEDS YOU,
HELD UP (blockers, leases), SESSIONS (every window of the rig's long-lived tmux
sessions with cmd, pid, started, uptime, live status, idle from read-only
tmux/crontab/file reads; `monitor:` in orch.yaml), PHASES (state, caps, use,
rest time from lib/phases.py), SCHEDULE (the rig's dated events file).
`--once` prints one full frame showing every item; the live view uses available
terminal height to show all items and only folds when space runs out.
"""
from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_parser import load                 # noqa: E402
from state_resolver import Resolver            # noqa: E402
from tmuxio import socket_args                 # noqa: E402

try:
    from rich import box
    from rich.console import Console, Group
    from rich.live import Live
    from rich.padding import Padding
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
except ImportError:                             # pragma: no cover
    sys.stderr.write("orch: the monitor needs `rich` (pip install --user rich)\n")
    raise SystemExit(2)

LIVE_STATES = {"RUNNING", "UNBLOCKING", "QUIET", "ORPHAN"}
HALT_STATES = {"BLOCKED", "ROUTE_A", "HALTED"}
# The monitor's whole palette: at most three accents beside the terminal's own text. Red says "needs you" or fault,
# green says running/ok, grey is secondary (times, ids, uptime, borders). Bold is emphasis, never a colour of its own;
# every coloured cell's own words say what the colour says. No other colour appears anywhere in this module.
FAULT = "red"
OK = "green"
GREY = "bright_black"
EMPH = "bold"
STATE_STYLE = {
    "READY": OK, "RUNNING": OK, "UNBLOCKING": OK,
    "QUIET": GREY, "ORPHAN": FAULT, "APPROVAL": FAULT,
    "MANUAL": FAULT, "WAITING": "", "AFTER": "",
    "PAUSED": GREY, "STOPPED": FAULT, "BLOCKED": FAULT,
    "ROUTE_A": FAULT, "HALTED": FAULT, "CLOSED": GREY,
}


def card(renderable: Any, title: str, *, subtitle: str = "",
         border_style: str = GREY, title_style: str | None = None) -> Panel:
    """Consistent rounded card with left-aligned styled title and subtle interior padding."""
    t_style = title_style or (f"bold {FAULT}" if border_style == FAULT else EMPH)
    title_text = Text(title, style=t_style)
    sub_text = Text(subtitle, style=GREY) if subtitle else None
    return Panel(
        renderable,
        title=title_text,
        title_align="left",
        subtitle=sub_text,
        subtitle_align="right",
        box=box.ROUNDED,
        border_style=border_style,
        padding=(0, 1),
    )


def selected_lanes(snap: Dict[str, Any], lane_filter: List[str]) -> List[Dict[str, Any]]:
    return [lv for lv in snap["lanes"]
            if not lane_filter or lv["lane"] in lane_filter]


def running_rows(lanes: Iterable[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    return [(lv, row) for lv in lanes for row in lv["rows"]
            if row["state"] in LIVE_STATES]


def first_open(lv: Dict[str, Any]) -> Dict[str, Any] | None:
    return next((row for row in lv["rows"] if row["state"] != "CLOSED"), None)


def row_after(lv: Dict[str, Any], current: Dict[str, Any]) -> Dict[str, Any] | None:
    seen = False
    for row in lv["rows"]:
        if seen and row["state"] != "CLOSED":
            return row
        if row is current or row["id"] == current["id"]:
            seen = True
    return None


def gate_is_open(snap: Dict[str, Any], rid: str) -> bool:
    return f"GO_{rid}" in set(snap.get("gates", []))


def lane_candidate(lv: Dict[str, Any]) -> Dict[str, Any] | None:
    live = next((row for row in lv["rows"] if row["state"] in LIVE_STATES), None)
    return row_after(lv, live) if live else first_open(lv)


def candidate_status(lv: Dict[str, Any], row: Dict[str, Any], snap: Dict[str, Any],
                     running_ids: set[str]) -> Tuple[str, str]:
    if lv.get("stopped"):
        return "STOPPED", "orch unstop"
    if lv.get("paused"):
        return "PAUSED", "orch resume"
    if row["state"] in HALT_STATES:
        return row["state"], row.get("note") or "lane halted"
    unmet = row.get("unmet_deps") or []
    if unmet:
        if all(dep in running_ids for dep in unmet):
            return "AFTER", ",".join(unmet)
        return "WAITING", ",".join(unmet)
    if row.get("gate") and not gate_is_open(snap, row["id"]):
        return "APPROVAL", f"orch approve {row['id']}"
    if row.get("executor") == "manual":
        return "MANUAL", f"open prompts/{row['id']}.manual.md"
    return "READY", "can dispatch"


def next_candidates(lanes: List[Dict[str, Any]], snap: Dict[str, Any],
                    limit: int = 5) -> List[Tuple[Dict[str, Any], Dict[str, Any], str, str]]:
    running_ids = {row["id"] for _, row in running_rows(lanes)}
    priority = {
        "READY": 0, "APPROVAL": 1, "MANUAL": 1, "AFTER": 2,
        "WAITING": 3, "BLOCKED": 4, "ROUTE_A": 4, "HALTED": 4,
        "PAUSED": 5, "STOPPED": 5,
    }
    out = []
    for lane_index, lv in enumerate(lanes):
        row = lane_candidate(lv)
        if not row:
            continue
        status, reason = candidate_status(lv, row, snap, running_ids)
        out.append((priority.get(status, 9), lane_index, lv, row, status, reason))
    out.sort(key=lambda item: (item[0], item[1]))
    return [(lv, row, status, reason) for _, _, lv, row, status, reason in out[:limit]]


def actionable_items(lanes: List[Dict[str, Any]], snap: Dict[str, Any]) -> Tuple[List[Tuple[str, str, str]], int]:
    items: List[Tuple[str, str, str]] = []
    future_approvals = 0
    running_by_lane = {lv["lane"] for lv, _ in running_rows(lanes)}
    for lv in lanes:
        for row in lv["rows"]:
            if row["state"] == "CLOSED":
                continue
            unmet = row.get("unmet_deps") or []
            if row.get("gate") and not gate_is_open(snap, row["id"]):
                if unmet:
                    future_approvals += 1
                else:
                    items.append(("APPROVE", row["id"], f"orch approve {row['id']}"))
                continue
            if row["state"] in HALT_STATES:
                items.append((row["state"], row["id"], row.get("note") or "inspect the row"))
            elif row["state"] == "ORPHAN":
                items.append(("ORPHAN", row["id"], f"close it or: orch adopt {row['id']}"))
            elif row.get("executor") == "manual" and not unmet and row["state"] not in LIVE_STATES:
                items.append(("MANUAL", row["id"], f"open prompts/{row['id']}.manual.md"))

        head = first_open(lv)
        if (head and lv["lane"] not in running_by_lane and not lv.get("watcher")
                and not lv.get("stopped") and not lv.get("paused")):
            status, _ = candidate_status(lv, head, snap, set())
            if status in {"READY", "APPROVAL", "MANUAL"}:
                items.append(("WATCHER", lv["lane"], f"{head['id']} is ready; orch start {lv['lane']}"))
    return items, future_approvals


def blocker_groups(candidates: List[Tuple[Dict[str, Any], Dict[str, Any], str, str]]) -> List[str]:
    dep_lanes: Dict[str, set[str]] = defaultdict(set)
    for lv, row, _, _ in candidates:
        for dep in row.get("unmet_deps") or []:
            dep_lanes[dep].add(lv["lane"])
    same_lanes: Dict[Tuple[str, ...], List[str]] = defaultdict(list)
    for dep, lanes in dep_lanes.items():
        same_lanes[tuple(sorted(lanes))].append(dep)
    lines = []
    for lanes, deps in sorted(same_lanes.items(), key=lambda item: (-len(item[0]), item[1])):
        verb = "blocks" if len(lanes) == 1 else "block"
        lines.append(f"{','.join(sorted(deps))} {verb} {len(lanes)} lane head"
                     f"{'s' if len(lanes) != 1 else ''}: {','.join(lanes)}")
    return lines


def duration_since(value: str, now: float | None = None) -> str:
    try:
        then = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").timestamp()
        seconds = max(0, int((now or time.time()) - then))
    except (TypeError, ValueError):
        return "?"
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    if seconds >= 60:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def held_up_lines(lanes: List[Dict[str, Any]], snap: Dict[str, Any],
                  candidates: List[Tuple[Dict[str, Any], Dict[str, Any], str, str]],
                  future_approvals: int, limit: int = 0) -> List[str]:
    lines = blocker_groups(candidates)
    quiet = [(lv["lane"], row) for lv, row in running_rows(lanes) if row["state"] == "QUIET"]
    for lane, row in quiet:
        lines.append(f"lane {lane}: {row['id']} quiet {max(0, row['idle_secs']) // 60}m")
    paused = [lv["lane"] for lv in lanes if lv.get("paused") or lv.get("stopped")]
    if paused:
        lines.append("paused/stopped lanes: " + ",".join(paused))
    down = [lv["lane"] for lv in lanes if not lv.get("watcher") and first_open(lv)]
    if down:
        lines.append(f"{len(down)}/{len(lanes)} lane watchers down: {','.join(down)}")
    if future_approvals:
        lines.append(f"{future_approvals} future approval{'s' if future_approvals != 1 else ''} (not ready yet)")
    for name, info in sorted((snap.get("leases") or {}).items()):
        lines.append(f"lease {name}: {info['owner']} for {duration_since(info['since'])}")
    if limit > 0 and len(lines) > limit:
        return lines[:limit] + [f"… {len(lines) - limit} more"]
    return lines or ["nothing is holding progress"]


def started_seconds(res: Resolver, rid: str) -> int | None:
    try:
        parts = (res.cfg.state / f"{rid}.window").read_text().split()
        started = int(parts[2])
        return max(0, int(time.time()) - started)
    except (OSError, ValueError, IndexError, AttributeError):
        pass
    try:
        epoch = int((res.st.dispatch(rid) or {}).get("epoch") or 0)
        if epoch > 0:
            return max(0, int(time.time()) - epoch)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def executor_model(cfg: Any, executor: str) -> str:
    """Pinned model id for `executor` from executors.variants.<x>.model or executors.models.<x>
    (falling back to a variant's base); empty string when unpinned."""
    if not executor or cfg is None:
        return ""
    if hasattr(cfg, "variants"):
        var = (cfg.variants() or {}).get(executor)
        if isinstance(var, dict) and var.get("model"):
            return str(var["model"]).strip()
    if hasattr(cfg, "model"):
        m = str(cfg.model(executor) or "").strip()
        if m:
            return m
        if hasattr(cfg, "base_of"):
            base = cfg.base_of(executor)
            if base and base != executor:
                return str(cfg.model(base) or "").strip()
        return ""
    data = getattr(cfg, "data", None) or {}
    execs = data.get("executors") or {}
    var = (execs.get("variants") or {}).get(executor)
    if isinstance(var, dict) and var.get("model"):
        return str(var["model"]).strip()
    return str((execs.get("models") or {}).get(executor) or "").strip()


def dispatched_executor(res: Resolver, row: Dict[str, Any]) -> str:
    """Actual executor dispatched for a running row (from state/<id>.dispatch.json, else row['executor'])."""
    try:
        d = res.st.dispatch(row["id"]) or {}
        if d.get("open") and d.get("executor"):
            return str(d["executor"])
    except Exception:                                   # noqa: BLE001
        pass
    return str(row.get("executor") or "")


def short_duration(seconds: int | None) -> str:
    if seconds is None:
        return "—"
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    if seconds >= 60:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds}s"


def following_id(lv: Dict[str, Any], row: Dict[str, Any]) -> str:
    nxt = row_after(lv, row)
    return nxt["id"] if nxt else "lane complete"


def task_label(row: Dict[str, Any]) -> str:
    """Short human-readable task title derived from row['plan'] (parent dir minus row-id prefix)."""
    plan = str(row.get("plan") or "").strip()
    if not plan:
        return "—"
    p = Path(plan)
    stem = p.parent.name if p.name.lower().endswith(".md") and p.parent.name not in ("", ".") else p.stem
    rid = str(row.get("id") or "")
    if rid and stem.lower().startswith(rid.lower()):
        rest = stem[len(rid):].lstrip("_- ")
        if rest:
            stem = rest
    return stem.replace("_", " ").strip() or plan


def row_leases(leases: Dict[str, Dict[str, str]] | None) -> Dict[str, str]:
    """Map row/owner id -> compact held-lease summary (e.g. 'cpu-test' or 'cpu-test×2,merge')."""
    if not leases:
        return {}
    counts: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for name, info in sorted(leases.items()):
        owner = str((info or {}).get("owner") or "").strip()
        if not owner:
            continue
        base = name.split("#", 1)[0]
        counts[owner][base] += 1
    out: Dict[str, str] = {}
    for owner, by_res in counts.items():
        parts = [f"{r}×{n}" if n > 1 else r for r, n in sorted(by_res.items())]
        out[owner] = ",".join(parts)
    return out


def header_panel(snap: Dict[str, Any], lanes: List[Dict[str, Any]], needs_n: int,
                 interval: float = 1.0, width: int = 120) -> Panel:
    closed = sum(lv["closed"] for lv in lanes)
    total = sum(lv["total"] for lv in lanes)
    running = len(running_rows(lanes))
    watchers = sum(bool(lv.get("watcher")) for lv in lanes)
    stats = Text()
    stats.append(f"{closed}/{total} closed", style=GREY)
    stats.append("  ·  ", style=GREY)
    stats.append(f"{running} running", style=OK if running else GREY)
    stats.append("  ·  ", style=GREY)
    stats.append(f"{needs_n} need you", style=FAULT if needs_n else GREY)
    stats.append("  ·  ", style=GREY)
    stats.append(f"{watchers}/{len(lanes)} watchers",
                 style=OK if watchers == len(lanes) and lanes else FAULT)
    clock = f"{datetime.now():%H:%M:%S} · {interval:g}s"
    if width >= 78:
        bar = Table.grid(expand=True)
        bar.add_column(ratio=1)
        bar.add_column(justify="right", no_wrap=True)
        bar.add_row(stats, Text(clock, style=GREY))
        body: Any = bar
        sub = ""
    else:
        body = stats
        sub = clock
    return card(body, snap["name"], subtitle=sub, border_style=GREY, title_style=EMPH)


def _running_pane_info(res: Resolver, rids: set[str], now: datetime) -> Dict[str, Dict[str, str]]:
    """Read-only pane state/activity for running rows from the cached tmux snapshot."""
    if not rids:
        return {}
    session = getattr(getattr(res, "cfg", None), "tmux_session", "")
    if not session:
        return {}
    snap = _cached("tmux", tmux_snapshot) or {}
    info = snap.get(session)
    if not info:
        return {}
    mcfg = monitor_config(res.cfg)
    out: Dict[str, Dict[str, str]] = {}
    for w in info.get("windows") or []:
        if w["name"] not in rids or w["dead"]:
            continue
        lines = _cached(f"pane:{w['id']}:{w['pid']}", lambda wid=w["id"]: pane_lines(wid))
        state, _ = pane_view(lines, mcfg) if lines else ("idle", "")
        if lines is None:
            state = "?"
        out[w["name"]] = {
            "state": state,
            "activity": _age(now.timestamp() - w["activity"]) if w["activity"] else "—",
        }
    return out


def _running_stack_item(res: Resolver, lv: Dict[str, Any], row: Dict[str, Any],
                        panes: Dict[str, Dict[str, str]], by_lease: Dict[str, str],
                        ellipsis: bool = False) -> List[Any]:
    """One running row as a head line and its task line. `ellipsis` keeps each line exactly one line tall (the live
    fit counts on that); the narrow-terminal form lets the task wrap so nothing is chopped."""
    ex = dispatched_executor(res, row)
    model = executor_model(getattr(res, "cfg", None), ex)
    uptime = short_duration(started_seconds(res, row["id"]))
    p = panes.get(row["id"])
    head = Text(no_wrap=ellipsis, overflow="ellipsis" if ellipsis else "fold")
    head.append(f"{lv['lane']} ", style=GREY)
    head.append(f"{row['id']} ", style=EMPH)
    head.append(f"{row['state']}", style=STATE_STYLE.get(row["state"], ""))
    if p:
        head.append(" · ", style=GREY)
        head.append(p["state"], style=WINDOW_STYLE.get(p["state"], ""))
        if p["state"] != "busy" and p["activity"] != "—":
            head.append(f" {p['activity']}", style=GREY)
    elif row["state"] == "QUIET":
        head.append(f" · quiet {max(0, row['idle_secs']) // 60}m", style=FAULT)
    head.append("  ", style=GREY)
    head.append(uptime, style="")
    head.append("  ", style=GREY)
    if model and ex and ex.lower() not in model.lower():
        head.append(f"{ex}/", style=GREY)
    head.append(model or ex or "—", style="" if model else GREY)
    att = int(row.get("attempt") or 0)
    if att > 1:
        head.append(f"  #{att}", style=FAULT)
    held_lease = by_lease.get(row["id"], "")
    if held_lease:
        head.append(f"  [{held_lease}]", style=FAULT)
    items: List[Any] = [head]
    t = task_label(row)
    if t and t != "—":
        task = Text(t, style=GREY, no_wrap=ellipsis, overflow="ellipsis" if ellipsis else "fold")
        items.append(Padding(task, (0, 0, 0, 2)))
    return items


def running_panel(res: Resolver, lanes: List[Dict[str, Any]], width: int, compact: bool = False,
                  rows_shown: int | None = None, rows_wrapped: int = 0,
                  leases: Dict[str, Dict[str, str]] | None = None) -> Panel:
    rows = running_rows(lanes)
    if not rows:
        return card(Text("nothing running", style=GREY), "RUNNING", border_style=GREY)
    if compact:                                         # tiny-terminal fallback: one wrapping line per lane
        if rows_shown:
            now = datetime.now()
            panes = _running_pane_info(res, {row["id"] for _, row in rows[:rows_shown]}, now)
            by_lease = row_leases(leases)
            items: List[Any] = []
            for i, (lv, row) in enumerate(rows[:rows_shown]):
                # the last give-back is the task itself: once every row is listed, its task goes from one
                # ellipsized line back to its full wrap, top row first
                items.extend(_running_stack_item(res, lv, row, panes, by_lease, ellipsis=i >= rows_wrapped))
            hidden = len(rows) - min(rows_shown, len(rows))
            if hidden > 0:
                items.append(Text(f"… {hidden} more rows", style=GREY))
            return card(Group(*items), f"RUNNING · {len(rows)}", border_style=GREY)
        lines = []
        for lv in lanes:
            by_state: Dict[str, List[str]] = defaultdict(list)
            for lv2, row in rows:
                if lv2 is lv:
                    by_state[row["state"]].append(row["id"])
            if not by_state:
                continue
            line = Text(f"{lv['lane']:<3} ", style=EMPH)
            for state, ids in by_state.items():
                line.append(f"{state} ({len(ids)}): ", style=STATE_STYLE.get(state, ""))
                line.append(" ".join(ids) + "  ", style="")
            lines.append(line)
        return card(Group(*lines), f"RUNNING · {len(rows)}", border_style=GREY)

    now = datetime.now()
    panes = _running_pane_info(res, {row["id"] for _, row in rows}, now)
    by_lease = row_leases(leases)

    # Narrow terminals (< 92 cols): stacked two-line wrapping entries so uptime, model and task never get chopped
    if width < 92:
        items: List[Any] = []
        for lv, row in rows:
            items.extend(_running_stack_item(res, lv, row, panes, by_lease))
        return card(Group(*items), f"RUNNING · {len(rows)}", border_style=GREY)

    full = width >= 120
    table = Table(box=None, expand=True, pad_edge=False, padding=(0, 1), header_style=GREY)
    table.add_column("lane", no_wrap=True)
    table.add_column("row", style=EMPH, no_wrap=True)
    table.add_column("state", no_wrap=True)
    table.add_column("exec", no_wrap=True)
    table.add_column("model", no_wrap=True)
    table.add_column("uptime", justify="right", no_wrap=True)
    table.add_column("now", no_wrap=True)
    table.add_column("idle", justify="right", no_wrap=True)
    if full:
        table.add_column("try", justify="right", no_wrap=True)
        table.add_column("lease", no_wrap=True)
    table.add_column("task", ratio=1)

    for lv, row in rows:
        ex = dispatched_executor(res, row)
        model = executor_model(getattr(res, "cfg", None), ex)
        uptime = short_duration(started_seconds(res, row["id"]))
        p = panes.get(row["id"])
        if p:
            pstate = p["state"]
            now_cell = Text(pstate, style=WINDOW_STYLE.get(pstate, ""))
            idle_cell = Text(p["activity"], style=GREY)
        else:
            if row["state"] == "QUIET":
                now_cell = Text(f"quiet {max(0, row['idle_secs']) // 60}m", style=FAULT)
            else:
                now_cell = Text("active", style=OK)
            idle_cell = Text(_age(row["idle_secs"]) if row["idle_secs"] >= 0 else "—", style=GREY)

        ex_label = ex + ("*" if row.get("exec_source") == "override" else "")
        values: List[Any] = [
            Text(lv["lane"], style=GREY),
            row["id"],
            Text(row["state"], style=STATE_STYLE.get(row["state"], "")),
            Text(ex_label or "—", style=""),
            Text(model or "—", style="" if model else GREY),
            Text(uptime, style=""),
            now_cell,
            idle_cell,
        ]
        if full:
            att = int(row.get("attempt") or 0)
            values.append(Text(f"#{att}" if att else "—", style=FAULT if att > 1 else GREY))
            held_lease = by_lease.get(row["id"], "")
            values.append(Text(held_lease or "—", style=FAULT if held_lease else GREY))
        values.append(Text(task_label(row), style="" if (p and p["state"] in ("busy", "limit")) else GREY))
        table.add_row(*values)

    return card(table, f"RUNNING · {len(rows)}", border_style=GREY)


def needs_panel(items: List[Tuple[str, str, str]], limit: int = 0,
                shown: int | None = None) -> Panel:
    """NEEDS YOU. `shown` is an exact count for the live fit (0 shows none plus a `… N more` line);
    `limit` keeps the older callers' meaning (0 = all)."""
    if not items:
        return card(Text("nothing needs you", style=OK), "NEEDS YOU", border_style=GREY)
    if shown is not None:
        count = max(0, min(int(shown), len(items)))
    else:
        count = len(items[:limit]) if limit > 0 else len(items)
    rows = items[:count]
    table = Table(box=None, expand=True, pad_edge=False, padding=(0, 1), show_header=False)
    table.add_column("kind", no_wrap=True)
    table.add_column("target", style=EMPH, no_wrap=True)
    table.add_column("action", ratio=1)
    for kind, target, instruction in rows:
        table.add_row(Text(kind, style=STATE_STYLE.get(kind, FAULT)), target, Text(instruction, style=""))
    body: Any = table if len(items) <= len(rows) else Group(table, Text(f"… {len(items) - len(rows)} more", style=GREY))
    return card(body, f"NEEDS YOU · {len(items)}", border_style=FAULT)


def held_panel(lines: List[str], shown: int | None = None) -> Panel:
    """HELD UP. `shown` is an exact count for the live fit (0 shows only the `… N more` line)."""
    if shown is not None and lines != ["nothing is holding progress"]:
        count = max(0, min(int(shown), len(lines)))
        shown_lines = lines[:count]
        hidden = len(lines) - count
        body = Group(*(Text(line, style=FAULT if ("block" in line or "down" in line) else GREY)
                       for line in shown_lines),
                     *([Text(f"… {hidden} more", style=GREY)] if hidden else []))
        urgent = any("block" in line or "down" in line for line in shown_lines)
        return card(body, "HELD UP", border_style=FAULT if urgent else GREY,
                    title_style=EMPH if (count or hidden) else GREY)
    clear = lines == ["nothing is holding progress"]
    urgent = any("block" in line or "down" in line for line in lines)
    body = Group(*(Text(line, style=FAULT if ("block" in line or "down" in line) else GREY)
                   for line in lines))
    return card(body, "HELD UP", border_style=FAULT if urgent else GREY,
                title_style=EMPH if not clear else GREY)


# -- SESSIONS: the rig's long-lived agent sessions (lane leads, a driver, a merge queue, a certifier ...) ------------
# Read-only: `tmux list-sessions/list-windows -F`, `tmux capture-pane -p`, `crontab -l`, file reads. No model, no
# network, no tmux keys. Configure per instance with an optional `monitor:` block in orch.yaml (absent: the panel says
# none are configured; `sessions: []` hides it). The framework names no sessions of its own:
#   monitor:
#     end_flag: ~/.local/state/myrig/end_time        # file holding the rig's end time (date -d syntax)
#     schedule_file: SCHEDULE.tsv                    # dated events (default <instance>/SCHEDULE.tsv; off hides)
#     sessions:
#       - {label: cert, tmux: myrig-cert, cron: cert_wake.sh, notes: CERT/2*.md, rule: on mail}
#       - {label: lead, tmux: myrig-lead, cron: "send-keys -t myrig-lead"}
#       - {label: engine, tmux: myrig}               # the engine's own session (project.tmux_session): the row windows
# `cron` is a substring naming the session's crontab line(s); `notes` a glob under the workspace whose newest file with a
# "Next pass: HH:MM" line gives the next start; `rule` the words shown when no time can be named.
# Every window of a listed session is a line: alive or dead, the pane's command, run time, busy / idle / waiting on a
# usage limit (busy_regex / limit_regex on the last pane_lines non-empty pane lines), and the last output line (the
# last non-empty line above the pane's footer — footer_regex, e.g. an input box's rule — that skip_regex does not drop).
DEFAULT_MONITOR: Dict[str, Any] = {
    "end_flag": "",
    "sessions": None,                                   # None = no monitor: block given
    "schedule_file": "",                                # '' = <instance>/SCHEDULE.tsv; false / off hides the panel
    "schedule_next": 0,                                 # 0 = show all upcoming; positive N caps to N
    "schedule_past": 3,                                 # past events shown
    "busy_regex": r"esc to interrupt",                  # an agent TUI mid-turn (Claude Code's spinner / footer)
    "limit_regex": r"(?i)usage limit|limit reached|hit your limit|limit will reset|\bresets?( at)? \d",
    "pane_lines": 10,                                   # trailing non-empty pane lines the regexes read
    "footer_regex": r"^\s*([─━═]{8,}|[╭╰┌└][─━═])",     # the pane's footer starts at the topmost match in that tail
    "skip_regex": r"^[\s─━═│┃╭╮╰╯┌┐└┘├┤┬┴┼>❯$#%]*$|⏵⏵|\? for shortcuts|shift\+tab to cycle",
}
INT_KEYS = ("schedule_next", "schedule_past", "pane_lines")
REGEX_KEYS = ("busy_regex", "limit_regex", "footer_regex", "skip_regex")
_CACHE: Dict[str, Tuple[float, Any]] = {}
CACHE_SECS = 5.0
AGENT_COMMANDS = {"claude", "node", "opencode", "codex", "python3", "python"}
NEVER = re.compile(r"(?!)")


def _cached(key: str, fn):
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_SECS:
        return hit[1]
    try:
        value = fn()
    except Exception:                                   # noqa: BLE001 — a monitor never crashes on a probe
        value = None
    _CACHE[key] = (time.time(), value)
    return value


def _run(cmd: List[str]) -> str | None:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def monitor_config(cfg: Any) -> Dict[str, Any]:
    """The `monitor:` block over DEFAULT_MONITOR; unknown keys ignored, a bad number keeps its default, and
    `problems` names what was set aside (a bad regex too) so the view can say so instead of failing."""
    block = (getattr(cfg, "data", None) or {}).get("monitor")
    out = dict(DEFAULT_MONITOR)
    probs: List[str] = []
    if isinstance(block, dict):
        out.update({k: v for k, v in block.items() if k in DEFAULT_MONITOR})
    for k in INT_KEYS:
        try:
            out[k] = max(0, int(out[k]))
        except (TypeError, ValueError):
            probs.append(f"monitor.{k} is not a number — {DEFAULT_MONITOR[k]} used")
            out[k] = DEFAULT_MONITOR[k]
    for k in REGEX_KEYS:
        try:
            out[k + "_re"] = re.compile(str(out[k])) if str(out[k] or "") else NEVER   # '' never matches
        except re.error:
            probs.append(f"monitor.{k} is not a valid regex — the default used")
            out[k + "_re"] = re.compile(DEFAULT_MONITOR[k])
    out["problems"] = probs
    return out


def _tmux(args: List[str]) -> str | None:
    return _run(["tmux", *socket_args(), *args])


WIN_FIELDS = ("session_name", "window_index", "window_name", "window_id", "window_activity", "pane_current_command",
              "window_active", "pane_dead", "pane_pid")


def tmux_snapshot() -> Dict[str, Dict[str, Any]]:
    """{session: {created, windows: [{index, name, id, activity, command, active, dead, pid}]}} (the active pane's
    command, pid and dead flag); {} when tmux is down."""
    sessions: Dict[str, Dict[str, Any]] = {}
    out = _tmux(["list-sessions", "-F", "#{session_name}\t#{session_created}"]) or ""
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[1].isdigit():
            sessions[parts[0]] = {"created": int(parts[1]), "windows": []}
    out = _tmux(["list-windows", "-a", "-F", "\t".join("#{%s}" % f for f in WIN_FIELDS)]) or ""
    for line in out.splitlines():
        p = line.split("\t")
        if len(p) != len(WIN_FIELDS) or p[0] not in sessions:
            continue
        num = lambda s: int(s) if s.isdigit() else 0           # noqa: E731
        sessions[p[0]]["windows"].append({"index": num(p[1]), "name": p[2], "id": p[3], "activity": num(p[4]),
                                          "command": p[5], "active": p[6] == "1", "dead": p[7] == "1",
                                          "pid": num(p[8])})
    for info in sessions.values():
        info["windows"].sort(key=lambda w: w["index"])
    return sessions


def pane_lines(target: str) -> List[str] | None:
    """The visible text of a window's active pane, non-empty lines only (`capture-pane -p`); None when unreadable."""
    out = _tmux(["capture-pane", "-p", "-t", target])
    if out is None:
        return None
    return [line.rstrip() for line in out.splitlines() if line.strip()]


def pane_view(lines: List[str], mcfg: Dict[str, Any]) -> Tuple[str, str]:
    """-> (busy | limit | idle, last output line). busy and limit read the last pane_lines lines (a busy pane is
    never 'limit': its own text may name a limit); the output region ends at the topmost footer_regex line of that
    tail, and the last output line is its last line that skip_regex does not drop."""
    n = max(1, int(mcfg.get("pane_lines") or DEFAULT_MONITOR["pane_lines"]))
    tail_from = max(0, len(lines) - n)
    tail = lines[tail_from:]
    busy_re, limit_re = mcfg.get("busy_regex_re", NEVER), mcfg.get("limit_regex_re", NEVER)
    footer_re, skip_re = mcfg.get("footer_regex_re", NEVER), mcfg.get("skip_regex_re", NEVER)
    state = ("busy" if any(busy_re.search(x) for x in tail)
             else "limit" if any(limit_re.search(x) for x in tail) else "idle")
    cut = next((tail_from + i for i, x in enumerate(tail) if footer_re.search(x)), len(lines))
    last = next((x.strip() for x in reversed(lines[:cut]) if not skip_re.search(x)), "")
    return state, last


_BTIME: List[float] = []


def proc_started(pid: int) -> float | None:
    """The start time (epoch) of a process, from /proc; None where there is no /proc or no such process."""
    if pid <= 0:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        ticks = int(stat[stat.rindex(")") + 2:].split()[19])        # field 22, starttime, in clock ticks since boot
        if not _BTIME:
            _BTIME.append(next(float(x.split()[1]) for x in Path("/proc/stat").read_text().splitlines()
                               if x.startswith("btime ")))
        return _BTIME[0] + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def window_rows(info: Dict[str, Any], mcfg: Dict[str, Any], now: datetime) -> List[Dict[str, Any]]:
    """One line per window of a session: name, alive, command, pid, started, run time (the pane process's start,
    else a window-name stamp, else the session's start), busy / idle / limit / dead, last activity, last output."""
    rows = []
    for w in info.get("windows") or []:
        lines = _cached(f"pane:{w['id']}:{w['pid']}", lambda wid=w["id"]: pane_lines(wid))
        state, last = pane_view(lines, mcfg) if lines else ("idle", "")
        if w["dead"]:
            state = "dead"
        elif lines is None:
            state = "?"
        started = proc_started(w["pid"]) or _window_started(w["name"], info["created"])
        started_str = datetime.fromtimestamp(started).strftime("%H:%M") if started else "—"
        rows.append({"index": w["index"], "name": w["name"], "alive": not w["dead"], "command": w["command"] or "—",
                     "pid": w["pid"], "started": started_str,
                     "runtime": _age(now.timestamp() - started), "state": state,
                     "activity": _age(now.timestamp() - w["activity"]) if w["activity"] else "—", "last": last})
    return rows


# cron: a minimal matcher for the five fields and the rig's `[ "$(date +FMT)" OP N ]` guards
def _field_values(spec: str, lo: int, hi: int) -> set:
    vals: set = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            step = int(s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
        else:
            a = int(part)
            b = hi if step > 1 else a
        vals.update(range(a, b + 1, step))
    return vals


GUARD_RE = re.compile(r'"\$\(date \+([^)"]*)\)"\s+(-le|-lt|-ge|-gt|-eq|-ne|=|!=)\s+"?([0-9]+)"?')


def _guard_ok(clause: str, when: datetime) -> bool:
    m = GUARD_RE.search(clause)
    if not m:
        return True                                     # not a date clause (e.g. tmux has-session): not ours to judge
    fmt, op, rhs = m.group(1).replace("\\%", "%"), m.group(2), m.group(3)
    lhs = when.strftime(fmt)
    if op in ("=", "!="):
        return (lhs == rhs) == (op == "=")
    a, b = int(lhs), int(rhs)
    return {"-le": a <= b, "-lt": a < b, "-ge": a >= b, "-gt": a > b, "-eq": a == b, "-ne": a != b}[op]


def parse_cron_line(line: str) -> Dict[str, Any] | None:
    """-> {marker, fields, guards, last_le} for a (possibly marker-commented) cron line; None if not a schedule."""
    marker = ""
    m = re.match(r"^#([A-Z]+[0-9]+) (.*)$", line)
    if m:
        marker, line = m.group(1), m.group(2)
    elif line.lstrip().startswith("#"):
        return None
    parts = line.split(None, 5)
    if len(parts) < 6:
        return None
    try:
        fields = [_field_values(parts[0], 0, 59), _field_values(parts[1], 0, 23), _field_values(parts[2], 1, 31),
                  _field_values(parts[3], 1, 12), {d % 7 for d in _field_values(parts[4], 0, 7)}]
    except ValueError:
        return None
    restricted = (parts[2] != "*", parts[4] != "*")
    guards = []
    rest = parts[5]
    cmd = rest.split(" # ", 1)[0]                       # the rig's lines end in "   # why"
    for g in re.finditer(r"\[ (.*?) \]", cmd):
        guards.append(re.split(r"\s+-o\s+", g.group(1)))
    les = [int(x) for x in re.findall(r'-le\s+"?([0-9]{10})"?', cmd)]
    return {"marker": marker, "fields": fields, "restricted": restricted, "guards": guards,
            "end": min(les) if les else None, "minute": parts[0]}


def cron_matches(spec: Dict[str, Any], when: datetime) -> bool:
    mi, hr, dom, mon, dow = spec["fields"]
    if when.minute not in mi or when.hour not in hr or when.month not in mon:
        return False
    wd = (when.weekday() + 1) % 7                       # cron: Sunday = 0
    d_ok, w_ok = when.day in dom, wd in dow
    if all(spec["restricted"]):
        day_ok = d_ok or w_ok
    else:
        day_ok = d_ok and w_ok
    return day_ok and all(any(_guard_ok(c, when) for c in group) for group in spec["guards"])


def next_cron_run(spec: Dict[str, Any], now: datetime, horizon_min: int = 36 * 60) -> datetime | None:
    t = now.replace(second=0, microsecond=0)
    for i in range(1, horizon_min + 1):
        cand = t + timedelta(minutes=i)
        if cron_matches(spec, cand):
            return cand
    return None


def crontab_lines() -> List[str]:
    return (_cached("crontab", lambda: _run(["crontab", "-l"])) or "").splitlines()


def _end_label(end: int | None) -> str:
    if not end:
        return ""
    s = str(end)
    return f"to {s[6:8]}/{s[4:6]} {s[8:10]}:59"


def cron_next(match: str, now: datetime) -> Tuple[datetime | None, str]:
    """Earliest next run among the live crontab lines containing `match`, with a short note
    (quiet markers, end guard); (None, reason) when nothing will run."""
    best: Tuple[datetime | None, str] = (None, "no cron line")
    quiet = []
    for line in crontab_lines():
        if match not in line:
            continue
        spec = parse_cron_line(line)
        if not spec:
            continue
        if spec["marker"]:
            quiet.append(spec["marker"])
            continue
        nxt = next_cron_run(spec, now)
        if nxt and (best[0] is None or nxt < best[0]):
            best = (nxt, _end_label(spec["end"]))
        elif best[0] is None:
            best = (None, f"cron ended ({_end_label(spec['end']) or 'guard'})")
    if best[0] is None and quiet:
        return None, "cron quiet (#" + ",#".join(sorted(set(quiet))) + ")"
    return best


def newest_next_pass(workspace: Path, pattern: str) -> Tuple[str, str] | None:
    """(note file name, HH:MM) from the newest note that names a `Next pass: HH:MM`."""
    files = sorted(workspace.glob(pattern), key=lambda p: p.name, reverse=True)[:12]
    for f in files:
        try:
            m = re.search(r"Next pass:?\**\s*([0-2][0-9]:[0-5][0-9])", f.read_text(errors="replace"))
        except OSError:
            continue
        if m:
            return f.stem, m.group(1)
    return None


def _age(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = max(0, int(seconds))
    if s >= 3600:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 60}m" if s >= 60 else f"{s}s"


def _window_started(name: str, fallback: int) -> float:
    m = re.search(r"(20[0-9]{6})_?([0-9]{4,6})$", name)
    if m:
        stamp = m.group(1) + m.group(2).ljust(6, "0")
        try:
            return datetime.strptime(stamp, "%Y%m%d%H%M%S").timestamp()
        except ValueError:
            pass
    return float(fallback)


def end_of_rig(path: str) -> Tuple[datetime | None, str]:
    p = Path(os.path.expanduser(path))
    try:
        raw = p.read_text().strip()
    except OSError:
        return None, "no end flag"
    m = re.search(r"(20[0-9]{2}-[0-9]{2}-[0-9]{2})[ T]([0-9]{2}:[0-9]{2})", raw)
    if not m:
        return None, "end flag unreadable"
    try:
        return datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M"), raw
    except ValueError:
        return None, "end flag unreadable"


def session_rows(cfg: Any, now: datetime | None = None) -> List[Dict[str, str]]:
    now = now or datetime.now()
    mcfg = monitor_config(cfg)
    snap = _cached("tmux", tmux_snapshot) or {}
    workspace = getattr(cfg, "workspace", None) or Path.cwd()
    rows = []
    for s in mcfg.get("sessions") or []:
        if not isinstance(s, dict) or not s.get("tmux"):
            continue
        label, name = str(s.get("label") or s["tmux"]), str(s["tmux"])
        info = snap.get(name)
        row = {"label": label, "session": name, "state": "down", "window": "—", "runtime": "—",
               "activity": "—", "next": "", "windows": []}
        if info:
            wins = info["windows"]
            win = (max(wins, key=lambda w: _window_started(w["name"], info["created"]))
                   if label.lower() in ("se", "deploy") and wins
                   else next((w for w in wins if w["active"]), wins[0] if wins else None))
            if win:
                busy = win["command"] in AGENT_COMMANDS
                row["state"] = "running" if busy else f"up ({win['command'] or 'idle'})"
                row["window"] = win["name"]
                row["runtime"] = _age(now.timestamp() - _window_started(win["name"], info["created"]))
                row["activity"] = _age(now.timestamp() - win["activity"]) + " ago" if win["activity"] else "—"
            else:
                row["state"] = "up"
            row["windows"] = window_rows(info, mcfg, now)
        nxt, note = cron_next(str(s["cron"]), now) if s.get("cron") else (None, "")
        parts = []
        if s.get("notes"):
            hit = _cached("notes:" + str(s["notes"]),
                          lambda pat=str(s["notes"]): newest_next_pass(Path(workspace), pat))
            if hit:
                hh, mm = (int(x) for x in hit[1].split(":"))
                try:                                    # the note's own stamp dates the HH:MM (yyyymmdd_hhmm)
                    base = datetime.strptime(hit[0][-13:], "%Y%m%d_%H%M")
                except ValueError:
                    base = now
                due = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if due < base:
                    due += timedelta(days=1)
                parts.append(f"note {hit[0][-4:]}: {hit[1]}" + (" (past)" if due < now else ""))
        if nxt is not None:
            what = "tick" if "send-keys" in str(s.get("cron")) else "check"
            parts.append(f"{what} {nxt:%H:%M}" + (f" ({note})" if note else ""))
            if what == "tick" and not info:
                parts[-1] += " no-op: session down"
        elif note:
            parts.append(note)
        if s.get("rule"):
            parts.append(str(s["rule"]))
        row["next"] = "; ".join(parts) or "—"
        rows.append(row)
    return rows


WINDOW_STYLE = {"busy": OK, "idle": GREY, "limit": FAULT, "dead": FAULT, "?": FAULT}


def _window_table(width: int, header: bool, win_width: int = 16, cmd_width: int = 8) -> Table:
    table = Table(box=None, expand=False, pad_edge=False, padding=(0, 1), show_header=header, header_style=GREY)
    table.add_column("window", width=win_width, no_wrap=True, overflow="ellipsis")
    if width >= 66:
        table.add_column("cmd", width=cmd_width, no_wrap=True, overflow="ellipsis")
    if width >= 88:
        table.add_column("pid", width=7, justify="right", no_wrap=True)
    if width >= 76:
        table.add_column("started", width=7, justify="right", no_wrap=True)
    table.add_column("uptime", width=6, justify="right", no_wrap=True)
    table.add_column("now", width=5, no_wrap=True)
    table.add_column("idle", width=6, justify="right", no_wrap=True)
    return table


def sessions_panel(cfg: Any, width: int, compact: bool = False,
                   skip_running_ids: set[str] | None = None,
                   idle_shown: int | None = None, idle_summary: bool = True,
                   engine_line: bool = True, sessions_shown: int | None = None) -> Panel | None:
    """Only the role windows, under one line per role session (label, tmux name, window count, cron / notes / rule
    next start). The engine's own session (project.tmux_session) is never expanded: its row windows are shown in
    RUNNING and only one summary line (window count, busy count) stays here, so a stray window is still visible. A
    configured session that is absent from tmux is shown as missing. compact: folds live idle role windows into one
    summary line. skip_running_ids is kept for callers; the engine is summarised now, so it changes nothing.
    For the live fit: idle_shown is how many idle windows stay individual across the role sessions (None = all;
    compact means 0), idle_summary adds the one `idle (N): …` line, engine_line adds the engine's summary line, and
    sessions_shown limits the role session lines (None = all)."""
    mcfg = monitor_config(cfg)
    if mcfg.get("sessions") is None:
        return card(Text("none configured — list the rig's long-lived sessions in orch.yaml monitor: sessions:",
                         style=GREY), "SESSIONS", border_style=GREY)
    if not mcfg.get("sessions"):
        return None
    rows = session_rows(cfg)
    end, raw = end_of_rig(str(mcfg.get("end_flag") or ""))
    if end:
        left = int((end - datetime.now()).total_seconds())
        subtitle = f"rig end {end:%a %d/%m %H:%M}" + (f" (in {_age(left)})" if left > 0 else " (passed)")
    else:
        subtitle = f"rig end: {raw}" if mcfg.get("end_flag") else ""
    engine_tmux = getattr(cfg, "tmux_session", "")
    idle_cap = 0 if compact else idle_shown
    idle_left = idle_cap                              # one budget across the role sessions, so the fit gives back one window at a time
    # Pre-split windows so every role table shares exact column alignment across sessions
    grouped = []
    all_shown = []
    role_index = 0
    for r in rows:
        engine = bool(engine_tmux) and r["session"] == engine_tmux
        if not engine:
            if sessions_shown is not None and role_index >= sessions_shown:
                continue
            role_index += 1
        shown, folded_idle = [], []
        if r["state"] != "down" and not engine:
            for w in r["windows"]:
                if w["state"] == "idle" and w["alive"] and idle_cap is not None:
                    if idle_left is not None and idle_left > 0:
                        shown.append(w)
                        all_shown.append(w)
                        idle_left -= 1
                    else:
                        folded_idle.append(w)
                else:
                    shown.append(w)
                    all_shown.append(w)
        grouped.append((r, shown, folded_idle, engine))
    win_width = min(18, max([6] + [len(w["name"]) + 3 for w in all_shown]))
    cmd_width = min(10, max([3] + [len(w["command"]) for w in all_shown]))
    parts: List[Any] = []
    header = True
    for r, shown, folded_idle, engine in grouped:
        line = Text(r["label"], style=EMPH)
        if r["label"] != r["session"]:
            line.append(f" [{r['session']}]", style=GREY)
        if r["state"] == "down":
            line.append("  missing", style=FAULT)
        else:
            wins = r["windows"]
            counts = {k: sum(w["state"] == k for w in wins) for k in ("busy", "limit", "dead")}
            line.append(f"  {len(wins)} window{'s' if len(wins) != 1 else ''}", style=GREY)
            for k, v in counts.items():
                if v:
                    line.append(f" · {v} {k}", style=WINDOW_STYLE[k])
        if r["next"] and r["next"] != "—":
            line.append(f"  next: {r['next']}", style=GREY)
        if engine and not engine_line:
            continue
        parts.append(line)
        if r["state"] == "down" or engine:
            continue                                   # engine row windows belong to RUNNING only
        if shown:
            table = _window_table(width, header, win_width=win_width, cmd_width=cmd_width)
            header = False
            for w in shown:
                active_row = w["state"] in ("busy", "limit")
                win_txt = Text(no_wrap=True, overflow="ellipsis")
                win_txt.append(f"{w['index']:>2} ", style=GREY)
                win_txt.append(w["name"], style=EMPH if active_row else (FAULT if not w["alive"] else GREY))
                values: List[Any] = [win_txt]
                if width >= 66:
                    values.append(Text(w["command"], style=GREY))
                if width >= 88:
                    values.append(Text(str(w["pid"]) if w.get("pid") else "—", style=GREY))
                if width >= 76:
                    values.append(Text(w.get("started") or "—", style=GREY))
                values.append(Text(w["runtime"], style="" if active_row else GREY))
                values.append(Text(w["state"], style=WINDOW_STYLE.get(w["state"], "")))
                values.append(Text(w["activity"], style=GREY))
                table.add_row(*values)
            parts.append(table)
        if folded_idle and idle_summary:
            parts.append(Text(f"  idle ({len(folded_idle)}): " + " ".join(w["name"] for w in folded_idle),
                              style=GREY))
    for p in mcfg["problems"]:
        parts.append(Text(p, style=FAULT))
    return card(Group(*parts), "SESSIONS", subtitle=subtitle, border_style=GREY)


# -- PHASES: the phase fence's record, read with lib/phases.py's own functions -------------------------------------
def _span(seconds: float) -> str:
    """A countdown or an age: 4d06h47m, 6h17m, 12m, 45s."""
    s = max(0, int(seconds))
    if s >= 86400:
        return f"{s // 86400}d{(s % 86400) // 3600:02d}h{(s % 3600) // 60:02d}m"
    if s >= 3600:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 60}m" if s >= 60 else f"{s}s"


def _short_ts(value: str) -> str:
    """'2026-11-27 10:06:54' -> '27/11 10:06' (as written when it does not parse)."""
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").strftime("%d/%m %H:%M")
    except ValueError:
        return str(value) or "?"


def _phase_change(hist: List[Dict[str, Any]], pid: str, state: str) -> Tuple[str, str]:
    """(when, why) of the latest history entry that moved phase `pid` to `state` ('rest' | 'closed')."""
    arrow = f"-> {state}"
    for h in reversed(hist):
        what = str(h.get("what") or "")
        if arrow not in what or not re.search(rf"(^|[\s;:]){re.escape(pid)}[\s:]", what):
            continue
        if what.startswith(f"{pid} ") and ": " in what:
            return str(h.get("ts") or ""), what.split(": ", 1)[1]
        return str(h.get("ts") or ""), what
    return "", ""


def phase_lines(cfg: Any, now: datetime | None = None, compact: bool = False,
                oneline: bool = False, detail_shown: int | None = None) -> List[Text] | None:
    """Two wrapping lines per phase: id, state, each cap's use (+ opened & rounds when not compact); then the rest
    time with its countdown (an open phase), or when and why it rested or closed. None when no phase fence.
    detail_shown (live fit): keep that many phases in the two-line form, the rest on one line."""
    import phases
    now = now or datetime.now()
    if not phases.active(cfg):
        return None
    out: List[Text] = []
    t = phases.tamper(cfg)
    if t:
        out.append(Text("⚠ " + t, style=FAULT))
    f = phases.Fence(cfg)
    if not f.phases:
        out.append(Text("no phase in the record: nothing is open", style=GREY))
    hist = phases.history(cfg)
    key = f"{getattr(cfg, 'instance', '')}"
    width = max([len(p) for p in f.phases] + [3])
    pad = " " * (width + 1)
    for idx, (pid, ph) in enumerate(f.phases.items()):
        one = oneline or (detail_shown is not None and idx >= detail_shown)
        caps = ph.get("caps") or {}
        use = _cached(f"phase-use:{key}:{pid}",
                      lambda p=pid, rec=ph, c=caps: phases.usage_text(c, phases.usage(cfg, p, rec, f=f)))
        state = ph["state"]
        line = Text(f"{pid:<{width}} ", style=EMPH)
        line.append(f"{state:<6} ", style={"open": OK, "rest": GREY}.get(state, GREY))
        line.append(use or "usage ?", style="")
        if not compact and not one:
            meta = f"  · opened {_short_ts(ph.get('opened') or '')}"
            if ph.get("rounds"):
                meta += f" · rounds {','.join(ph['rounds'])}"
            line.append(meta, style=GREY)
        sub = Text("" if one else pad)
        if one:
            sub.append(" · ", style=GREY)
        if state == "open":
            cap = _cached(f"phase-cap:{key}:{pid}",
                          lambda p=pid, rec=ph: phases.cap_reached(cfg, p, rec, f=f))
            due = phases.rest_at(ph)
            if cap:
                sub.append(f"at its {cap} — rests on the engine's next tick", style=FAULT)
            elif due is not None:
                left = due - now.timestamp()
                fmt = "%d/%m %H:%M" if one else "%a %d/%m %H:%M:%S"
                sub.append(f"rests {datetime.fromtimestamp(due):{fmt}}",
                           style=FAULT if left < 86400 else "")
                sub.append(f" (in {_span(left)})" if left > 0 else " (due: on the engine's next tick)", style="")
                others = [k for k in caps if k != "days"]
                if others and not one:
                    sub.append(f", or sooner at its {'/'.join(others)} cap", style=GREY)
            else:
                sub.append("no days cap: rests at a cap or when the Owner rests it" if caps
                           else "no caps: runs until the Owner rests it", style=GREY)
        else:
            when = str(ph.get("rested" if state == "rest" else "closed") or "")
            why = str(ph.get("rest_reason" if state == "rest" else "close_reason") or "")
            if not when or not why:
                h_when, h_why = _phase_change(hist, pid, state)
                when, why = when or h_when, why or h_why
            verb = "rested" if state == "rest" else "closed"
            sub.append(f"{verb} {_short_ts(when) if when else '(time not recorded)'}",
                       style=GREY)
            sub.append(f" — {why}" if why else " — (no reason recorded)", style="")
        if one:
            line.append_text(sub)
            out.append(line)
        else:
            out.append(line)
            out.append(sub)
    return out


def phases_panel(cfg: Any, now: datetime | None = None, compact: bool = False,
                 oneline: bool = False, detail_shown: int | None = None) -> Panel | None:
    try:
        lines = phase_lines(cfg, now, compact, oneline=oneline, detail_shown=detail_shown)
    except Exception as e:                              # noqa: BLE001 — the monitor never crashes on a read
        lines = [Text(f"the phase record could not be read ({type(e).__name__})", style=FAULT)]
    if lines is None:
        return None
    return card(Group(*lines), "PHASES", border_style=GREY)


# -- SCHEDULE: the rig's dated events, one per line: YYYY-MM-DD HH:MM<TAB>label<TAB>by ------------------------------
SCHED_WHEN = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")


def _printable(text: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in text)


def parse_schedule(text: str) -> Tuple[List[Tuple[datetime, str, str]], List[Tuple[int, str, str]]]:
    """-> (events sorted by time, file order kept within a minute; malformed lines as (line number, text, field)).
    Blank lines and `#` lines are skipped. `field` names what could not be read (the three columns, the label, or the
    date and time), so the view can say which part of the line is wrong, not only that it is."""
    events: List[Tuple[datetime, str, str]] = []
    bad: List[Tuple[int, str, str]] = []
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        when = None
        field = ""
        if not SCHED_WHEN.match(parts[0].strip()):
            field = "when (YYYY-MM-DD HH:MM)"
        elif len(parts) != 3:
            field = "3 tab-separated columns"
        elif not parts[1].strip():
            field = "label"
        else:
            try:
                when = datetime.strptime(parts[0].strip(), "%Y-%m-%d %H:%M")
            except ValueError:
                field = "when (a real date and time)"
        if when is None:
            bad.append((n, line, field or "when (YYYY-MM-DD HH:MM)"))
            continue
        events.append((when, _printable(parts[1].strip()), _printable(parts[2].strip())))
    events.sort(key=lambda e: e[0])
    return events, bad


def schedule_path(cfg: Any, mcfg: Dict[str, Any]) -> Path | None:
    """monitor.schedule_file (relative: to the instance; ~ expanded), default <instance>/SCHEDULE.tsv; None = off."""
    v = mcfg.get("schedule_file")
    if v is False or str(v).strip().lower() == "off":
        return None
    inst = Path(getattr(cfg, "instance", None) or Path.cwd())
    if not v:
        return inst / "SCHEDULE.tsv"
    p = Path(os.path.expanduser(str(v)))
    return p if p.is_absolute() else inst / p


def schedule_panel(cfg: Any, now: datetime | None = None, compact: bool = False,
                   max_next: int = 0, shown: int | None = None,
                   past: int | None = None) -> Panel | None:
    now = now or datetime.now()
    mcfg = monitor_config(cfg)
    path = schedule_path(cfg, mcfg)
    if path is None:
        return None
    try:
        shown_path = str(path.relative_to(Path(cfg.instance)))
    except (ValueError, AttributeError, TypeError):
        shown_path = str(path)
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return card(Text(f"no schedule file ({shown_path})", style=GREY), "SCHEDULE", border_style=GREY)
    events, bad = parse_schedule(text)
    cfg_next = mcfg["schedule_next"]                    # 0 = show all upcoming
    if shown is not None:                               # the live fit: an exact count
        n_next = max(0, int(shown))
    elif max_next > 0:
        n_next = min(max_next, cfg_next) if cfg_next > 0 else max_next
    elif compact:
        n_next = min(3, cfg_next) if cfg_next > 0 else 3
    else:
        n_next = cfg_next                               # 0 means unlimited
    if past is not None:                                # the live fit: an exact past count
        n_past = max(0, int(past))
    else:
        n_past = (min(1, mcfg["schedule_past"])
                  if (compact or max_next > 0) else mcfg["schedule_past"])
    recent = [e for e in events if e[0] <= now][-n_past:] if n_past else []
    upcoming = [e for e in events if e[0] > now]
    shown_up = upcoming[:n_next] if (shown is not None or n_next > 0) else upcoming
    table = Table(box=None, expand=True, pad_edge=False, padding=(0, 1), show_header=False)
    table.add_column("when", no_wrap=True)
    table.add_column("label", ratio=1)
    table.add_column("by", no_wrap=True)
    table.add_column("left", justify="right", no_wrap=True)
    for when, label, by in recent:
        table.add_row(Text(f"{when:%a %d/%m %H:%M}", style=GREY), Text(label, style=GREY),
                      Text(by or "—", style=GREY), Text(f"{_span((now - when).total_seconds())} ago", style=GREY))
    for i, (when, label, by) in enumerate(shown_up):
        left = (when - now).total_seconds()
        style = EMPH if i == 0 else ""
        table.add_row(Text(f"{when:%a %d/%m %H:%M}", style=style), Text(label, style=style),
                      Text(by or "—", style=GREY), Text(f"in {_span(left)}", style=style))
    parts: List[Any] = [table] if recent or shown_up else []
    if not events:
        parts.append(Text(f"no events in {shown_path}", style=GREY))
    elif not upcoming:
        parts.append(Text("nothing upcoming", style=GREY))
    if len(upcoming) > len(shown_up):
        parts.append(Text(f"… {len(upcoming) - len(shown_up)} more upcoming", style=GREY))
    for n, line, field in bad[:3]:
        parts.append(Text(f"line {n} malformed (could not read {field}; want "
                          f"YYYY-MM-DD HH:MM<TAB>label<TAB>by): {_printable(line.strip())}",
                          style=FAULT))
    if len(bad) > 3:
        parts.append(Text(f"… {len(bad) - 3} more malformed lines", style=FAULT))
    return card(Group(*parts), "SCHEDULE", subtitle=shown_path, border_style=FAULT if bad else GREY)


# -- MAIL helpers (kept read-only for callers/tests; not rendered in the main monitor frame) ------------------------
def mail_rows(cfg: Any) -> List[Dict[str, Any]] | None:
    """[{box, unread, total, newest, waiting}] per `<box>.jsonl`; None when there is no mail directory."""
    env = os.environ.get("ORCH_MAIL_DIR")
    d = Path(env) if env else Path(cfg.state) / "mail"
    if not d.is_dir():
        return None
    import mail
    rows = []
    for p in sorted(d.glob("*.jsonl")):
        who = p.stem
        msgs = mail._messages(d, who)
        rows.append({"box": who, "unread": max(0, len(msgs) - mail._cursor(d, who)), "total": len(msgs),
                     "newest": max((str(m.get("ts") or "") for m in msgs), default=""),
                     "waiting": mail._waiting(d, who)})
    return rows


def mail_panel(cfg: Any, width: int, now: datetime | None = None, compact: bool = False) -> Panel | None:
    """A grid of mailboxes: unread/total, the newest message's time, `wait` while a live `orch mail wait` blocks on
    it. compact: only boxes with unread mail or a live wait, the rest counted."""
    now = now or datetime.now()
    try:
        rows = mail_rows(cfg)
    except Exception as e:                              # noqa: BLE001
        return card(Text(f"mail could not be read ({type(e).__name__})", style=FAULT),
                    "MAIL", border_style=FAULT)
    if rows is None:
        return None
    if not rows:
        return card(Text("no mailboxes", style=GREY), "MAIL", border_style=GREY)
    unread = sum(r["unread"] for r in rows)
    cells = []
    shown = [r for r in rows if r["unread"] or r["waiting"]] if compact else rows
    for r in shown:
        newest = r["newest"]
        if newest[:10] == f"{now:%Y-%m-%d}":
            newest = newest[11:16]
        elif newest:
            newest = _short_ts(newest)
        has_unread = bool(r["unread"])
        name_style = FAULT if has_unread else (OK if r["waiting"] else GREY)
        cell = Text(f"{r['box'][:12]:<12} ", style=name_style, no_wrap=True, overflow="ellipsis")
        cell.append(f"{r['unread']:>2}/{r['total']:<3}", style=FAULT if has_unread else GREY)
        cell.append(f" {newest or '—':<11}", style=GREY)
        if r["waiting"]:
            cell.append(" wait", style=OK)
        cells.append(cell)
    if len(shown) < len(rows):
        cells.append(Text(f"+ {len(rows) - len(shown)} read, no wait", style=GREY))
    cols = max(1, min(len(cells), (width - 4) // 38))
    grid = Table.grid(expand=True, padding=(0, 2, 0, 0))
    for _ in range(cols):
        grid.add_column(ratio=1)
    for i in range(0, len(cells), cols):
        chunk = cells[i:i + cols]
        grid.add_row(*(chunk + [Text("")] * (cols - len(chunk))))
    title = f"MAIL · {unread} unread" if unread else "MAIL"
    return card(grid, title, subtitle="unread/total · newest", border_style=FAULT if unread else GREY)


def lane_line(lv: Dict[str, Any]) -> Text:
    row = next((r for r in lv["rows"] if r["state"] in LIVE_STATES), None) or first_open(lv)
    watcher = "●" if lv.get("watcher") else "○"
    line = Text()
    line.append(f"{watcher} ", style=OK if lv.get("watcher") else FAULT)
    line.append(f"{lv['lane']} ", style=EMPH)
    line.append(f"{lv['closed']}/{lv['total']}  ", style=GREY)
    if row:
        line.append(f"{row['id']} ", style=EMPH)
        line.append(row["state"], style=STATE_STYLE.get(row["state"], ""))
    else:
        line.append("complete", style=OK)
    return line


def lanes_panel(lanes: List[Dict[str, Any]], width: int) -> Panel:
    columns = 2 if width >= 62 and len(lanes) > 1 else 1
    grid = Table.grid(expand=True, padding=(0, 2, 0, 0))
    for _ in range(columns):
        grid.add_column(ratio=1)
    lines = [lane_line(lv) for lv in lanes]
    for i in range(0, len(lines), columns):
        chunk = lines[i:i + columns]
        grid.add_row(*(chunk + [Text("")] * (columns - len(chunk))))
    return card(grid, "LANES", subtitle="● up  ○ down", border_style=GREY)


def frame_height(renderable: Any, width: int) -> int:
    probe = Console(file=io.StringIO(), width=width, color_system=None)
    return len(probe.render_lines(renderable, probe.options.reset_height(), pad=False))


def side_by_side(a: Any, b: Any, width: int, at: int = 100, ratios: Tuple[int, int] = (1, 1)) -> Any:
    """Two rounded cards in one row from `at` columns with a 1-char gutter and equalized height, else stacked."""
    if a is None or b is None:
        return a if b is None else b
    if width >= at:
        total_r = ratios[0] + ratios[1]
        w_a = max(16, (width - 1) * ratios[0] // total_r)
        w_b = max(16, width - 1 - w_a)
        if isinstance(a, Panel) and isinstance(b, Panel):
            a.height = b.height = None
            h = max(frame_height(a, w_a), frame_height(b, w_b))
            a.height = b.height = h
        pair = Table.grid(expand=False)
        pair.add_column(width=w_a)
        pair.add_column(width=1)
        pair.add_column(width=w_b)
        pair.add_row(a, "", b)
        return pair
    if isinstance(a, Panel):
        a.height = None
    if isinstance(b, Panel):
        b.height = None
    return Group(a, b)


def schedule_counts(cfg: Any, now: datetime | None = None) -> Tuple[int, int]:
    """(upcoming events, past events the panel shows in full) so the live fit can give back one event at a time."""
    now = now or datetime.now()
    mcfg = monitor_config(cfg)
    path = schedule_path(cfg, mcfg)
    if path is None:
        return 0, 0
    try:
        events, _ = parse_schedule(path.read_text(errors="replace"))
    except OSError:
        return 0, 0
    upcoming = sum(1 for e in events if e[0] > now)
    past = sum(1 for e in events if e[0] <= now)
    return upcoming, min(past, mcfg["schedule_past"])


def phase_total(cfg: Any) -> int:
    """How many phases the PHASES card can detail (0 when there is no phase fence)."""
    try:
        import phases
        return len(phases.Fence(cfg).phases) if phases.active(cfg) else 0
    except Exception:                                   # noqa: BLE001 — the monitor never crashes on a read
        return 0


def build(res: Resolver, lane_filter: List[str], next_n: int,
          interval: float = 1.0, width: int | None = None, fit_lines: int = 0) -> Group:
    """One frame. fit_lines (the live view: the terminal's height): show every item in every box whenever it fits.
    When it does not, fold only the overflow and then give the lines back in a fixed order of priority: an idle
    window, one SCHEDULE event, one NEEDS YOU / HELD UP item, one phase detail line, then one folded RUNNING row
    (two lines). RUNNING stays whole while anything else can still give way, and is folded only when nothing else
    will do."""
    snap = res.resolve()
    lanes = selected_lanes(snap, lane_filter)
    terminal = shutil.get_terminal_size((120, 40))
    width = width or terminal.columns
    now = datetime.now()
    needs, future = actionable_items(lanes, snap)
    cands = next_candidates(lanes, snap, len(lanes))
    header = header_panel(snap, lanes, len(needs), interval, width=width)
    live_ids = {row["id"] for _, row in running_rows(lanes)}
    held = held_up_lines(lanes, snap, cands, future)
    held_n = 0 if held == ["nothing is holding progress"] else len(held)
    idle_total = 0
    engine_tmux = getattr(res.cfg, "tmux_session", "")
    for r in session_rows(res.cfg, now):
        if r["session"] != engine_tmux:
            idle_total += sum(1 for w in r["windows"] if w["state"] == "idle" and w["alive"])
    n_upcoming, n_past = schedule_counts(res.cfg, now)
    n_phases = phase_total(res.cfg)
    cards = {"needs", "held", "sessions", "schedule", "phases"}

    def state(whole: bool = False) -> Dict[str, Any]:
        """The most folded frame: every card in its one-line form, nothing given back yet."""
        return {"whole": whole, "cards": set(cards), "needs": 0, "held": 0, "idle": 0,
                "summary": False, "engine": False, "sched": 0, "past": 0, "detail": 0, "rows": 0,
                "wrapped": 0}

    def render(st: Dict[str, Any]) -> Group:
        parts: List[Any] = [header, running_panel(res, lanes, width, compact=not st["whole"],
                                                  rows_shown=st["rows"] if not st["whole"] else None,
                                                  rows_wrapped=st["wrapped"] if not st["whole"] else 0,
                                                  leases=snap.get("leases"))]
        needs_p = needs_panel(needs, shown=st["needs"]) if "needs" in st["cards"] else None
        held_p = held_panel(held, shown=st["held"]) if "held" in st["cards"] else None
        pair = side_by_side(needs_p, held_p, width, at=88)
        if pair is not None:
            parts.append(pair)
        if "sessions" in st["cards"]:
            sp = sessions_panel(res.cfg, width, idle_shown=st["idle"], idle_summary=st["summary"],
                                engine_line=st["engine"], skip_running_ids=live_ids)
            if sp is not None:
                parts.append(sp)
        ph = (phases_panel(res.cfg, now, detail_shown=st["detail"] if n_phases else None)
              if "phases" in st["cards"] else None)
        sc = (schedule_panel(res.cfg, now, shown=st["sched"], past=st["past"])
              if "schedule" in st["cards"] else None)
        pair = side_by_side(ph, sc, width, at=105, ratios=(2, 3))
        if pair is not None:
            parts.append(pair)
        return Group(*parts)

    def full() -> Dict[str, Any]:
        return {"whole": True, "cards": set(cards), "needs": len(needs), "held": held_n,
                "idle": idle_total, "summary": True, "engine": True, "sched": n_upcoming,
                "past": n_past, "detail": n_phases}

    if not fit_lines:
        return render(full())
    if frame_height(render(full()), width) <= fit_lines:
        return render(full())

    def fitted(whole: bool) -> Tuple[int, Group] | None:
        """The fullest frame of this RUNNING form that fits: drop whole cards only when the folded form cannot,
        give them back greedily, then binary-search the longest fitting prefix of one-line give-backs."""
        st = state(whole)
        if frame_height(render(st), width) > fit_lines:
            for card in ("schedule", "phases", "sessions", "needs", "held"):
                st["cards"].discard(card)
                if frame_height(render(st), width) <= fit_lines:
                    break
        if frame_height(render(st), width) > fit_lines:
            return None
        for card in ("needs", "held", "schedule", "phases", "sessions"):
            if card in st["cards"]:
                continue
            cand = {**st, "cards": set(st["cards"]) | {card}}
            if frame_height(render(cand), width) <= fit_lines:
                st = cand
        steps = []
        if "sessions" in st["cards"]:
            steps.append(lambda s: s.__setitem__("engine", True))
            if idle_total:
                steps.append(lambda s: s.__setitem__("summary", True))
            steps.extend(lambda s: s.__setitem__("idle", s["idle"] + 1) for _ in range(idle_total))
        if "schedule" in st["cards"]:
            steps.extend(lambda s: s.__setitem__("sched", s["sched"] + 1) for _ in range(n_upcoming))
            steps.extend(lambda s: s.__setitem__("past", s["past"] + 1) for _ in range(n_past))
        steps.extend(lambda s: s.__setitem__("needs", s["needs"] + 1) for _ in range(len(needs)))
        steps.extend(lambda s: s.__setitem__("held", s["held"] + 1) for _ in range(held_n))
        steps.extend(lambda s: s.__setitem__("detail", s["detail"] + 1) for _ in range(n_phases))
        # RUNNING is whole whenever it fits; when even the folded cards have all been given back and the height is
        # still not reached, the folded RUNNING gives rows back one at a time (two lines each) rather than leaving
        # the terminal empty. Widen a row only after every other card is already whole.
        if not st["whole"]:
            steps.extend(lambda s: s.__setitem__("rows", s["rows"] + 1) for _ in range(len(running_rows(lanes))))
            steps.extend(lambda s: s.__setitem__("wrapped", s["wrapped"] + 1)
                         for _ in range(len(running_rows(lanes))))
        best, best_frame = st, render(st)
        lo, hi = 0, len(steps)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            cand = {**st, "cards": set(st["cards"])}
            for step in steps[:mid]:
                step(cand)
            frame = render(cand)
            if frame_height(frame, width) <= fit_lines:
                lo, best, best_frame = mid, cand, frame
            else:
                hi = mid - 1
        return frame_height(best_frame, width), best_frame

    whole = fitted(True)
    compact = fitted(False)
    # RUNNING whole whenever it still fills the height (within the frame's two-line tolerance); compact otherwise.
    floor = min(fit_lines, frame_height(render(full()), width)) - 2
    if whole is not None and (whole[0] >= floor or compact is None):
        return whole[1]
    if compact is not None:
        return compact[1]
    if whole is not None:
        return whole[1]
    return render(full())


def live_console(no_color: bool) -> Console:
    """The live view's Console. rich freezes width and height for the whole run when LINES/COLUMNS are in the
    environment, so the live console is built without them and its size then follows the terminal every frame."""
    environ = {k: v for k, v in os.environ.items() if k not in ("LINES", "COLUMNS")}
    return Console(no_color=no_color, _environ=environ)


def main() -> int:
    ap = argparse.ArgumentParser(prog="orch monitor")
    ap.add_argument("--interval", type=float, default=1.0,
                    help="refresh interval in seconds (default: 1)")
    ap.add_argument("--next", type=int, default=5, dest="next_n",
                    help="kept for old callers; the next-up panel was removed (2026-11-24)")
    ap.add_argument("--lane", action="append", default=[],
                    help="restrict the view to a lane (repeatable)")
    ap.add_argument("--once", action="store_true", help="render one snapshot and exit")
    ap.add_argument("--no-color", action="store_true", help="disable terminal colours")
    args = ap.parse_args()
    if args.interval <= 0:
        ap.error("--interval must be greater than zero")
    if args.next_n <= 0:
        ap.error("--next must be greater than zero")

    cfg = load()
    if args.once:
        console = Console(no_color=args.no_color)
        console.print(build(Resolver(cfg), args.lane, args.next_n, args.interval, width=console.width))
        return 0
    console = live_console(args.no_color)
    with Live(console=console, screen=True, refresh_per_second=8) as live:
        try:
            while True:
                live.update(build(Resolver(cfg), args.lane, args.next_n, args.interval,
                                  width=console.size.width, fit_lines=console.size.height))
                time.sleep(args.interval)
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
