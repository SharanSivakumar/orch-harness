#!/usr/bin/env python3
"""tmux, read and written in one place.

One `list-windows` per engine tick feeds every liveness question. Identity is
"<window_id> <pane_pid>": a window that merely wears a row's name is not that
row's session (v1 ORPHAN rule, kept).
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
FMT = "#{window_name}\t#{pane_dead}\t#{window_activity}\t#{window_id}\t#{pane_pid}\t#{pane_dead_status}"


_INSTANCE_SOCKET: Dict[str, str] = {}


def _instance_socket() -> str:
    """project.tmux_socket of the instance named by $ORCH_INSTANCE ("" when unset, unreadable or not configured).
    Read once per instance per process: the engine, the bot, `orch mail --ring`, the monitor and every other caller
    reach the rig's own server from orch.yaml alone, with no environment of their own (a systemd unit, a cron line)."""
    inst = os.environ.get("ORCH_INSTANCE", "").strip()
    if not inst:
        return ""
    if inst not in _INSTANCE_SOCKET:
        name = ""
        try:
            import yaml  # the framework's one dependency (config_parser)
            from pathlib import Path
            p = Path(inst)
            p = p / "orch.yaml" if p.is_dir() else p
            data = yaml.safe_load(p.read_text()) or {}
            name = str(((data.get("project") or {}).get("tmux_socket")) or "").strip()
        except Exception:
            name = ""
        _INSTANCE_SOCKET[inst] = name
    return _INSTANCE_SOCKET[inst]


def socket_name() -> str:
    """The tmux server every framework call uses: $ORCH_TMUX_SOCKET when set (a test's or sandbox's private server),
    else the instance's project.tmux_socket (a rig on its own named server), else "" (the user's default
    server, unchanged for a rig that names none)."""
    return os.environ.get("ORCH_TMUX_SOCKET", "").strip() or _instance_socket()


def socket_args() -> List[str]:
    """`tmux -L <name>` for socket_name(); [] for the default server. Tests and sandboxes set ORCH_TMUX_SOCKET (with a
    private TMUX_TMPDIR and no TMUX) so that nothing they do can reach a real rig's server."""
    name = socket_name()
    return ["-L", name] if name else []


def cli() -> str:
    """The tmux command line an operator types to reach the same server (for printed hints): `tmux` or `tmux -L <name>`."""
    name = socket_name()
    return f"tmux -L {name}" if name else "tmux"


def _run(args: List[str], timeout: int = 15, data: Optional[str] = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["tmux", *socket_args(), *args], capture_output=True, text=True, timeout=timeout, input=data)
    except Exception as e:  # tmux missing or wedged: callers treat it as "no windows"
        return subprocess.CompletedProcess(args, 99, "", str(e))


class Win(dict):
    @property
    def ident(self) -> str:
        return f"{self['wid']} {self['pid']}"


def windows(session: str) -> Dict[str, Win]:
    """name -> Win(alive, dead_status, activity, wid, pid). If two windows share a name,
    the live one wins (a dead pane left by remain-on-exit is never a candidate)."""
    p = _run(["list-windows", "-t", f"={session}", "-F", FMT])
    out: Dict[str, Win] = {}
    if p.returncode != 0:
        return out
    for line in p.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        name, dead, act, wid, pid = parts[:5]
        dstat = parts[5] if len(parts) > 5 else ""
        w = Win(alive=(dead != "1"), activity=int(act) if act.isdigit() else 0,
                wid=wid, pid=pid, dead_status=dstat)
        if name in out and out[name]["alive"] and not w["alive"]:
            continue
        out[name] = w
    return out


def has_session(session: str) -> bool:
    return _run(["has-session", "-t", f"={session}"]).returncode == 0


def ensure_session(session: str, cwd: str) -> None:
    if not has_session(session):
        _run(["new-session", "-d", "-s", session, "-n", "control", "-c", cwd])
    # dead panes stay so the engine can read their exit status; the reaper clears them
    _run(["set-option", "-t", f"={session}", "remain-on-exit", "on"])


def new_window(session: str, name: str, cwd: str, command: str) -> Optional[str]:
    """-> '<window_id> <pane_pid>' of the window created, or None."""
    p = _run(["new-window", "-d", "-P", "-F", "#{window_id} #{pane_pid}", "-t", f"={session}:",
              "-n", name, "-c", cwd, command])
    if p.returncode != 0:
        return None
    return p.stdout.strip() or None


def _stat(pid: int) -> Optional[Tuple[int, int, str]]:
    """(ppid, sid, starttime) from /proc/<pid>/stat, or None once the process is gone."""
    try:
        with open(f"/proc/{pid}/stat") as fh:
            f = fh.read().rsplit(")", 1)[1].split()
        return int(f[1]), int(f[3]), f[19]
    except (OSError, IndexError, ValueError):
        return None


LAUNCH_MARK = "ORCH_KILL_BY_PID"    # lib/launch.sh exports it for an executor listed in executors.kill_by_pid
JOB_MARK = "ORCH_DETACHED_JOB"      # lib/longrun.sh sets it on a job meant to outlive its window


def _detached(pid: int, sid: int) -> bool:
    """A job the session deliberately detached (`orch longrun`: setsid nohup, stdin /dev/null)
    outlives its window; a helper that merely leads its own session (stdin a pipe or socket) does not."""
    try:
        return sid == pid and os.readlink(f"/proc/{pid}/fd/0") == "/dev/null"
    except OSError:
        return False


def _environ(pid: int) -> bytes:
    """Raw /proc/<pid>/environ (b"" once it is gone). Read for the two markers below only."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            return fh.read()
    except OSError:
        return b""


def _marked(raw: bytes, key: str) -> bool:
    return f"{key}=1".encode() + b"\0" in raw


def _kill_by_pid(pid: int) -> bool:
    """A process of a session whose executor is listed in executors.kill_by_pid (lib/launch.sh exported the
    marker): OpenCode's `serve` helper leads its own session with stdin /dev/null — the shape of a detached
    job — but it is still the row's, not a job the row detached on purpose."""
    return _marked(_environ(pid), LAUNCH_MARK)


def _detached_job(pid: int) -> bool:
    """A job `orch longrun` started (lib/longrun.sh sets ORCH_DETACHED_JOB=1): it outlives its window even
    when the row's executor is listed in executors.kill_by_pid."""
    return _marked(_environ(pid), JOB_MARK)


def _launch_path(state: Optional[Path], name: str) -> Optional[Path]:
    if not name:
        return None
    if state is None:
        inst = os.environ.get("ORCH_INSTANCE", "").strip()
        state = Path(inst) / "state" if inst else None
    return (state / f"{name}.launch") if state else None


def launch_record(state: Optional[Path], name: str) -> Optional[Dict[str, object]]:
    """The record lib/launch.sh wrote for the session window `name`: {"boot", "tag", "kill", "pids":
    [(pid, starttime)]}. None once there is none, it is unreadable, or it belongs to an earlier boot
    (a pid from a previous boot is never signalled). `kill` is true only for an executor listed in
    executors.kill_by_pid, so a row retried on an unlisted executor keeps today's path."""
    p = _launch_path(state, name)
    if p is None:
        return None
    try:
        raw = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("boot") != boot_id():
        return None
    pids: List[Tuple[int, str]] = []
    for item in raw.get("pids") or []:
        if isinstance(item, list) and len(item) == 2:
            try:
                pids.append((int(item[0]), str(item[1])))
            except (TypeError, ValueError):
                continue
    return {"boot": raw.get("boot"), "tag": str(raw.get("tag") or ""),
            "kill": raw.get("kill") is True, "pids": pids}


def write_launch_record(path: Path, tag: str, kill: bool, pids: List[int]) -> bool:
    """Write the launch record (boot id, tag, the switch's decision, and each pid with its start time so a
    reused pid is never signalled). Called by lib/launch.sh; False when the path cannot be written."""
    rows = []
    for pid in pids:
        st = _stat(int(pid))
        if st:
            rows.append([int(pid), st[2]])
    rec = {"boot": boot_id(), "tag": tag, "kill": bool(kill), "pids": rows}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec) + "\n")
        return True
    except OSError:
        return False


def is_tmux(pid: int) -> bool:
    """A tmux server or client. Never a target of a tree kill: a pane's process tree, or a process that merely
    inherited a launch tag from the pane that started it (a test sandbox's tmux server!), must not take a whole
    tmux server — and with it every other session on it — down."""
    try:
        with open(f"/proc/{pid}/comm") as fh:
            return fh.read().strip().startswith("tmux")
    except OSError:
        return False


def tree(root: int, keep_detached: bool = False) -> List[Tuple[int, str]]:
    """root and every descendant as (pid, starttime), skipping detached jobs and their subtrees, and any tmux
    process (see is_tmux). keep_detached=True is the executors.kill_by_pid path (lib/launch.sh marks the session):
    a process that leads its own session with stdin /dev/null is kept — OpenCode's `serve` helper — unless
    `orch longrun` marked it as a job that outlives its window."""
    kids: Dict[int, List[int]] = {}
    info: Dict[int, Tuple[int, int, str]] = {}
    for d in os.listdir("/proc"):
        if d.isdigit() and (st := _stat(int(d))):
            info[int(d)] = st
            kids.setdefault(st[0], []).append(int(d))
    out, todo = [], [root]
    while todo:
        pid = todo.pop()
        if pid not in info or is_tmux(pid):
            continue
        if pid != root:
            if keep_detached:
                if _detached_job(pid):
                    continue
            elif _detached(pid, info[pid][1]):
                continue
        out.append((pid, info[pid][2]))
        todo.extend(kids.get(pid, []))
    return out

def _lineage() -> List[int]:
    """This process and its ancestors: a window kill never signals the caller's own chain."""
    out, pid = [], os.getpid()
    while pid > 1 and (st := _stat(pid)):
        out.append(pid)
        pid = st[0]
    return out


def _signal_all(procs: List[Tuple[int, str]], sig: int) -> None:
    for pid, start in procs:
        if pid <= 1 or is_tmux(pid):       # last line of defence: never init, never a tmux server or client
            continue
        st = _stat(pid)
        if st and st[2] == start:          # the same process, never a reused pid
            try:
                os.kill(pid, sig)
            except OSError:
                pass


SPARED: List[Tuple[int, str]] = []   # the last kill_by_pid pass's spared shared helpers (read by tests and logs)


def _socket_owners() -> Dict[str, int]:
    """socket inode -> pid, for every process whose fds this user may read."""
    out: Dict[str, int] = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            fds = os.listdir(f"/proc/{d}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                t = os.readlink(f"/proc/{d}/fd/{fd}")
            except OSError:
                continue
            if t.startswith("socket:["):
                out[t[8:-1]] = int(d)
    return out


def _ss(args: List[str]) -> List[List[str]]:
    try:
        p = subprocess.run(["ss", "-H", *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return [ln.split() for ln in p.stdout.splitlines() if ln.strip()] if p.returncode == 0 else []


def serving_outside(procs: List[Tuple[int, str]]) -> List[int]:
    """The processes of `procs` that serve a client outside `procs` — a helper shared with another session (OpenCode's
    per-user `serve --service` would be one if a row started it): ending it would end that other session's client
    too. Server side only: a unix socket accepted on a bound path, or a TCP connection on a port the process
    listens on, whose peer socket is held by a process outside `procs` (never this process's own chain, never tmux).
    A connection the process opened itself (a bus, a model API) does not count. [] when `ss` is unavailable."""
    inset = {pid for pid, _ in procs}
    owners = _socket_owners()
    mine = set(_lineage())

    def foreign(q: Optional[int]) -> bool:
        return q is not None and q not in inset and q not in mine and q > 1 and not is_tmux(q)

    out = set()
    # unix: Netid State Recv-Q Send-Q Local Port Peer Port ... ; the server side carries the bound path
    for f in _ss(["-xn"]):
        if len(f) >= 8 and f[4] != "*" and owners.get(f[5]) in inset and foreign(owners.get(f[7])):
            out.add(owners[f[5]])
    # tcp: listening ports of the set, then established connections on them whose peer is held outside
    def ino(f: List[str]) -> str:
        return next((x[4:] for x in f if x.startswith("ino:")), "")
    ports = set()
    for f in _ss(["-tlne"]):
        if len(f) >= 4 and owners.get(ino(f)) in inset:
            ports.add(f[3].rsplit(":", 1)[-1])
    if ports:
        est = _ss(["-tne", "state", "established"])
        by_ends = {(f[2], f[3]): ino(f) for f in est if len(f) >= 4}
        for f in est:
            if len(f) >= 4 and f[2].rsplit(":", 1)[-1] in ports and owners.get(ino(f)) in inset:
                if foreign(owners.get(by_ends.get((f[3], f[2]), ""))):
                    out.add(owners[ino(f)])
    return sorted(out)


def _spare_shared(procs: List[Tuple[int, str]]) -> List[Tuple[int, str]]:
    """Drop every process that serves a client outside the set, with its descendants in the set."""
    shared = set(serving_outside(procs))
    if not shared:
        SPARED[:] = []
        return procs
    keep, parent = [], {}
    for pid, _ in procs:
        st = _stat(pid)
        parent[pid] = st[0] if st else 0
    for pr in procs:
        pid, chain = pr[0], set()
        while pid > 1 and pid not in chain:
            chain.add(pid)
            pid = parent.get(pid) or ((_stat(pid) or (0,))[0])
        if not chain & shared:
            keep.append(pr)
    SPARED[:] = [pr for pr in procs if pr not in keep]
    return keep


def kill(session: str, target: str, grace: float = 5.0, state: Any = None) -> bool:
    """target: a window id (@12) or a name. Closing a window HUPs its pane, which a TUI such as
    OpenCode ignores (and its `serve` helper leads its own session), so the pane's process tree
    is ended too: SIGTERM now, SIGKILL after `grace` seconds. Detached jobs are left alone.

    An executor listed in executors.kill_by_pid (`state` = its state dir): the processes lib/launch.sh
    recorded for the window — and their descendants, and orphans still carrying its launch tag — are ended,
    including a helper that leads its own session (tree/tagged keep_detached). A job `orch longrun` started
    stays: it carries ORCH_DETACHED_JOB=1. Every other executor keeps the path above, byte for byte."""
    t = target if target.startswith("@") else f"={session}:={target}"
    # list-panes, never display-message: display-message falls back to the session's current
    # window when the target is gone, and that window may be the engine's own.
    p = _run(["list-panes", "-t", t, "-F", "#{pane_pid}\t#{window_name}"])
    pids: List[int] = []
    name = ""
    if p.returncode == 0:
        for line in (p.stdout or "").splitlines():
            first, _, win = line.partition("\t")
            if first.strip().isdigit():
                pids.append(int(first.strip()))
            if not name and win.strip():
                name = win.strip()
    if not name and not target.startswith("@"):
        name = target.lstrip("=").split(":")[-1]
    rec = launch_record(state, name)
    mine = set(_lineage())
    if rec and rec.get("kill"):
        procs: List[Tuple[int, str]] = []
        for pid, start in rec["pids"]:
            st = _stat(pid)
            if st and st[2] == start:                  # the recorded process, never a reused pid
                procs += [pr for pr in tree(pid, keep_detached=True) if pr[0] not in mine]
        procs += [pr for pr in tagged(rec["tag"], keep_detached=True) if pr[0] not in mine]
        procs = sorted(set(procs))
        procs = _spare_shared(procs)            # a helper another session uses is never ended with this row
    else:
        procs = [pr for pid in pids for pr in tree(pid) if pr[0] not in mine]
    ok = _run(["kill-window", "-t", t]).returncode == 0
    if procs:
        _signal_all(procs, signal.SIGTERM)
        threading.Thread(target=_finish, args=(procs, grace)).start()
    return ok


def kill_if_listed(session: str, name: str, state: Any = None, grace: float = 5.0) -> bool:
    """The executors.kill_by_pid path for a caller that does not kill a window today (park, reset, halt, a dead
    window): signal the processes lib/launch.sh recorded when the row's executor is listed, then remove the window
    if one is left. A row whose record says kill=false — every executor not listed — is untouched, so its path
    stays exactly as it was. False when there was no record that asks for a kill."""
    rec = launch_record(state, name)
    if not rec or not rec.get("kill"):
        return False
    return kill(session, name, grace=grace, state=state)


def _finish(procs: List[Tuple[int, str]], grace: float) -> None:
    """SIGKILL whatever of `procs` is still alive after `grace` seconds; return early once all are gone."""
    end = time.time() + grace
    while time.time() < end:
        if not any((st := _stat(pid)) and st[2] == start for pid, start in procs):
            return
        time.sleep(0.2)
    _signal_all(procs, signal.SIGKILL)


def capture(session: str, target: str, lines: int = 60) -> str:
    t = target if target.startswith("@") else f"={session}:={target}"
    p = _run(["capture-pane", "-p", "-J", "-t", t, "-S", f"-{lines}"])
    return ANSI.sub("", p.stdout or "")


def tail_lines(text: str, n: int) -> List[str]:
    keep = [l.rstrip() for l in text.splitlines() if l.strip()]
    return keep[-n:]


def send_text(session: str, target: str, text: str, enter: bool = True) -> bool:
    """Type text into a pane as one bracketed paste (a multi-line kick stays one message), then Enter.

    `-p` asks tmux for bracketed paste: a TUI that turns the mode on receives the text inside the
    paste markers, so its newlines are text and not seven submitted turns. A pane whose program did
    not ask gets the bytes unwrapped (measured on tmux 3.4: a `cat` pane receives the plain text)."""
    t = target if target.startswith("@") else f"={session}:={target}"
    buf = f"orch-{abs(hash((target, text))) % 10**8}"
    if _run(["load-buffer", "-b", buf, "-"], data=text).returncode != 0:
        return False
    if _run(["paste-buffer", "-p", "-d", "-b", buf, "-t", t]).returncode != 0:
        return False
    if enter:
        _run(["send-keys", "-t", t, "Enter"])
    return True


def send_keys(session: str, target: str, *keys: str) -> bool:
    t = target if target.startswith("@") else f"={session}:={target}"
    return _run(["send-keys", "-t", t, *keys]).returncode == 0


def respawn(session: str, name: str, command: str) -> bool:
    return _run(["respawn-window", "-k", "-t", f"={session}:={name}", command]).returncode == 0


def session_created(session: str) -> int:
    """Epoch the tmux session was (re)created; 0 when it does not exist. A session newer than a
    dispatch means the tmux server (or the host) went away under that dispatch."""
    p = _run(["list-sessions", "-F", "#{session_name}\t#{session_created}"])
    if p.returncode != 0:
        return 0
    for line in (p.stdout or "").splitlines():
        name, _, created = line.partition("\t")
        if name == session and created.strip().isdigit():
            return int(created.strip())
    return 0


def boot_id() -> str:
    """This host boot's id (Linux); '' elsewhere. ORCH_BOOT_ID overrides it (tests)."""
    import os
    if os.environ.get("ORCH_BOOT_ID"):
        return os.environ["ORCH_BOOT_ID"]
    try:
        return open("/proc/sys/kernel/random/boot_id").read().strip()
    except Exception:
        return ""


def tagged(tag: str, keep_detached: bool = False) -> List[Tuple[int, str]]:
    """Processes whose environment carries ORCH_LAUNCH_TAG=<tag> (lib/launch.sh sets it for its adapter): the
    adapter's descendants that were orphaned (their parent died first) and so are no longer in `tree()`.
    Jobs the session deliberately detached are skipped, as in tree(); keep_detached=True (the
    executors.kill_by_pid path) keeps a helper that leads its own session, but still skips an `orch longrun` job."""
    if not tag:
        return []
    needle = f"ORCH_LAUNCH_TAG={tag}".encode() + b"\0"
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        pid = int(d)
        st = _stat(pid)
        if not st or pid <= 1 or is_tmux(pid):
            continue
        if not keep_detached and _detached(pid, st[1]):
            continue
        raw = _environ(pid)
        if needle not in raw:
            continue
        if keep_detached and _marked(raw, JOB_MARK):
            continue
        out.append((pid, st[2]))
    return out


def killtree(root: int, grace: float = 5.0, tag: str = "", keep_detached: Optional[bool] = None) -> None:
    """End `root`, its descendants and any orphaned process carrying `tag` (not this process's own chain):
    SIGTERM now, SIGKILL after `grace` seconds, waiting here. lib/launch.sh calls it when its window is closed
    from outside (a plain `tmux kill-window`, a lost tmux server). keep_detached=True (executors.kill_by_pid)
    also ends a helper that leads its own session; an `orch longrun` job stays. None reads the launch marker
    from this process's own environment (launch.sh exported it for a listed executor)."""
    if keep_detached is None:
        keep_detached = _kill_by_pid(os.getpid())
    mine = set(_lineage())
    procs = {pr for pr in tree(root, keep_detached=keep_detached) + tagged(tag, keep_detached=keep_detached)
             if pr[0] not in mine}
    if not procs:
        return
    procs = sorted(procs)
    if keep_detached:
        procs = _spare_shared(procs)           # a helper another session uses is never ended with this row
        if not procs:
            return
    _signal_all(procs, signal.SIGTERM)
    _finish(procs, grace)
    # whatever was started or orphaned meanwhile
    late = [pr for pr in tagged(tag, keep_detached=keep_detached) if pr[0] not in mine and pr not in procs
            and pr not in SPARED]
    if late:
        _signal_all(late, signal.SIGKILL)


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 5 and sys.argv[1] == "record":
        # record <state>/<sid>.launch <tag> <kill 0|1> <pid>... — lib/launch.sh, inside the row's window
        _path = Path(sys.argv[2])
        _tag = sys.argv[3]
        _kill = sys.argv[4] == "1"
        sys.exit(0 if write_launch_record(_path, _tag, _kill, [int(x) for x in sys.argv[5:] if x.isdigit()]) else 1)
    if len(sys.argv) >= 3 and sys.argv[1] == "killtree":
        for _sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(_sig, signal.SIG_IGN)     # a group-wide signal must not stop the clean-up
        _keep = (sys.argv[5] == "1") if len(sys.argv) > 5 else None
        killtree(int(sys.argv[2]), float(sys.argv[3]) if len(sys.argv) > 3 else 5.0,
                 sys.argv[4] if len(sys.argv) > 4 else "", _keep)
        sys.exit(0)
    print("usage: tmuxio.py killtree <pid> [grace-seconds] [tag] [keep-detached 0|1]")
    print("       tmuxio.py record <state>/<sid>.launch <tag> <kill 0|1> <pid>...")
    sys.exit(2)
