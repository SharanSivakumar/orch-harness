#!/usr/bin/env python3
"""mail.py — short messages between rig sessions (rows, leads, a driver), by file, with a blocking wait.

Why: sessions told each other things by typing into tmux panes. A paste lands mid-turn, is lost when the pane is busy,
and a long instruction pasted into a pane is context the recipient pays for every turn after. Here a message is one
line (<= MAX_TEXT chars) plus an optional `ref` (a path the recipient reads only if it needs to): instructions live in
files, the message points at them. A recipient that has nothing to do until a message arrives runs `orch mail wait`
as a background command: it blocks at no token cost and returns the new messages the moment one lands.

    orch mail send <to> [--from <me>] [--kind <k>] [--ref <path>] [--ring] "<one line>"
    orch mail wait <me> [--timeout <s>] [--kind <k>[,<k>]]    block until unread mail; print it; mark it read
    orch mail read <me> [--peek]                            print unread mail and mark it read (--peek: keep it unread)
    orch mail inbox [<me>]                                  unread counts per recipient (or one)
    orch mail register <name> <tmux-target>                 where a --ring doorbell for <name> is typed
    orch mail selftest

Store: <instance>/state/mail/ (or $ORCH_MAIL_DIR): `<to>.jsonl` (append-only, one JSON object per message, under an
flock), `<to>.cursor` (the count of messages read), `<to>.waiting` (the pid of a live `wait`), `ADDRESSES` (name ->
tmux target). Kinds are free words; the rig's convention: ready, question, answer, info, wake.
--ring types a one-line doorbell (`mail: <n> new for <to> — orch mail read <to>`) into the recipient's pane, only when no
`wait` of that recipient is live (a live wait wakes by itself) and the pane exists. Never the message text itself.
Exit codes: 0 ok / mail printed; 2 usage; 3 wait timed out with no mail; 4 refused (text too long, bad name).
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import List, Optional

MAX_TEXT = 240
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
POLL_S = float(os.environ.get("ORCH_MAIL_POLL_S", "2"))


def mail_dir() -> Path:
    env = os.environ.get("ORCH_MAIL_DIR")
    if env:
        d = Path(env)
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import config_parser  # noqa: E402
        d = config_parser.load().state / "mail"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _check_name(name: str) -> None:
    if not NAME.match(name or ""):
        print(f"MAIL_REFUSED bad name {name!r}", file=sys.stderr)
        sys.exit(4)


def _box(d: Path, who: str) -> Path:
    return d / f"{who}.jsonl"


def _cursor(d: Path, who: str) -> int:
    try:
        return int((d / f"{who}.cursor").read_text().strip() or 0)
    except (OSError, ValueError):
        return 0


def _set_cursor(d: Path, who: str, n: int) -> None:
    tmp = d / f"{who}.cursor.tmp"
    tmp.write_text(str(n))
    os.replace(tmp, d / f"{who}.cursor")


def _messages(d: Path, who: str) -> List[dict]:
    out = []
    try:
        with open(_box(d, who), encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        out.append({"id": "?", "from": "?", "kind": "corrupt", "text": "(unreadable line)"})
    except OSError:
        pass
    return out


def _fmt(m: dict) -> str:
    ref = f" ref={m['ref']}" if m.get("ref") else ""
    return f"MAIL {m.get('id')} {m.get('ts', '')} from={m.get('from')} kind={m.get('kind')}{ref} :: {m.get('text', '')}"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def _waiting(d: Path, who: str) -> bool:
    try:
        return _alive(int((d / f"{who}.waiting").read_text().strip()))
    except (OSError, ValueError):
        return False


def _ring(d: Path, who: str, unread: int) -> str:
    if _waiting(d, who):
        return "waiter"
    target = ""
    try:
        for line in (d / "ADDRESSES").read_text().splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and parts[0] == who:
                target = parts[1]
    except OSError:
        pass
    if not target:
        return "no-address"
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import tmuxio  # noqa: E402
    session, _, window = target.partition(":")
    if window and window not in tmuxio.windows(session):
        return "no-pane"
    ok = tmuxio.send_text(session, window or session, f"mail: {unread} new for {who} — orch mail read {who}")
    return "rung" if ok else "ring-failed"


def cmd_send(a) -> int:
    _check_name(a.to)
    _check_name(a.sender)
    text = " ".join(a.text).strip()
    if not text or "\n" in text or len(text) > MAX_TEXT:
        print(f"MAIL_REFUSED text must be one line of 1..{MAX_TEXT} chars (got {len(text)}); put the detail in a file "
              "and pass it as --ref", file=sys.stderr)
        return 4
    d = mail_dir()
    with open(d / ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        n = len(_messages(d, a.to)) + 1
        msg = {"id": f"{a.to}-{n}", "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "from": a.sender, "to": a.to,
               "kind": a.kind, "text": text}
        if a.ref:
            msg["ref"] = a.ref
        with open(_box(d, a.to), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(msg, ensure_ascii=False, sort_keys=True) + "\n")
    unread = n - _cursor(d, a.to)
    ring = _ring(d, a.to, unread) if a.ring else "off"
    print(f"MAIL_SENT {msg['id']} to={a.to} unread={unread} ring={ring}")
    return 0


def _take(d: Path, who: str, kinds: Optional[set], peek: bool) -> List[dict]:
    with open(d / ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        msgs = _messages(d, who)
        cur = _cursor(d, who)
        new = msgs[cur:]
        if kinds:
            # a kind filter wakes on the first unread message of a wanted kind and returns every unread message up to and
            # including it, in order: nothing is skipped, and an older message of another kind never blocks the wait
            # (rig review 2026-11-17: the old filter stopped at it, so the wait hung to its timeout and, the waiter being
            # live, the doorbell was suppressed too)
            hit = next((i for i, m in enumerate(new) if m.get("kind") in kinds), None)
            new = [] if hit is None else new[: hit + 1]
        if new and not peek:
            _set_cursor(d, who, cur + len(new))
        return new


def cmd_read(a) -> int:
    _check_name(a.me)
    d = mail_dir()
    new = _take(d, a.me, None, a.peek)
    for m in new:
        print(_fmt(m))
    if not new:
        print(f"MAIL_NONE {a.me}")
    return 0


def cmd_wait(a) -> int:
    _check_name(a.me)
    d = mail_dir()
    kinds = set(k for k in (a.kind or "").split(",") if k) or None
    marker = d / f"{a.me}.waiting"
    marker.write_text(str(os.getpid()))
    deadline = time.time() + a.timeout
    try:
        while True:
            new = _take(d, a.me, kinds, False)
            if new:
                for m in new:
                    print(_fmt(m))
                return 0
            if time.time() >= deadline:
                print(f"MAIL_TIMEOUT {a.me} after {a.timeout}s")
                return 3
            time.sleep(POLL_S)
    finally:
        try:
            if marker.read_text().strip() == str(os.getpid()):
                marker.unlink()
        except OSError:
            pass


def cmd_inbox(a) -> int:
    d = mail_dir()
    names = [a.me] if a.me else sorted(p.stem for p in d.glob("*.jsonl"))
    for who in names:
        total = len(_messages(d, who))
        print(f"INBOX {who} unread={total - _cursor(d, who)} total={total} waiting={'yes' if _waiting(d, who) else 'no'}")
    return 0


def cmd_register(a) -> int:
    _check_name(a.name)
    d = mail_dir()
    with open(d / ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lines = []
        try:
            lines = [l for l in (d / "ADDRESSES").read_text().splitlines() if not l.startswith(a.name + "\t")]
        except OSError:
            pass
        lines.append(f"{a.name}\t{a.target}")
        (d / "ADDRESSES").write_text("\n".join(lines) + "\n")
    print(f"MAIL_REGISTERED {a.name} -> {a.target}")
    return 0


def selftest() -> int:
    import subprocess
    import tempfile
    t = tempfile.mkdtemp()
    env = dict(os.environ, ORCH_MAIL_DIR=t, ORCH_MAIL_POLL_S="0.1")
    me = [sys.executable, os.path.abspath(__file__)]

    def run(*args, timeout=20):
        return subprocess.run(me + list(args), env=env, capture_output=True, text=True, timeout=timeout)

    def check(name, cond):
        if not cond:
            print(f"SELFTEST FAIL {name}")
            sys.exit(1)

    r = run("send", "SE", "--from", "B1", "--kind", "ready", "--ref", "PHASE/B1/READY_FOR_SE", "B1 ready")
    check("send", r.returncode == 0 and "MAIL_SENT SE-1 to=SE unread=1 ring=off" in r.stdout)
    check("long text refused", run("send", "SE", "x" * (MAX_TEXT + 1)).returncode == 4)
    check("bad name refused", run("send", "../SE", "hi").returncode == 4)
    r = run("read", "SE", "--peek")
    check("peek", "MAIL SE-1" in r.stdout and "ref=PHASE/B1/READY_FOR_SE" in r.stdout)
    r = run("read", "SE")
    check("read", "MAIL SE-1" in r.stdout)
    check("read empties", "MAIL_NONE SE" in run("read", "SE").stdout)
    r = run("wait", "SE", "--timeout", "1")
    check("wait times out", r.returncode == 3 and "MAIL_TIMEOUT" in r.stdout)
    # a wait blocks until a message lands, then returns it at once
    p = subprocess.Popen(me + ["wait", "B1", "--timeout", "20"], env=env, stdout=subprocess.PIPE, text=True)
    time.sleep(0.5)
    check("waiter marked", "waiting=yes" in run("inbox", "B1").stdout)
    r = run("send", "B1", "--from", "SE", "--kind", "answer", "--ring", "rebase on int and re-run")
    check("ring skipped for a live waiter", "ring=waiter" in r.stdout)
    out, _ = p.communicate(timeout=10)
    check("wait returns the message", p.returncode == 0 and "MAIL B1-1" in out and "kind=answer" in out)
    check("waiter cleared", "waiting=no" in run("inbox", "B1").stdout)
    # a kind filter never skips an earlier message of another kind, and is never blocked by it
    run("send", "B1", "--kind", "info", "first")
    r = run("wait", "B1", "--timeout", "1", "--kind", "answer")
    check("kind filter waits while only another kind is unread", r.returncode == 3)
    run("send", "B1", "--kind", "answer", "second")
    run("send", "B1", "--kind", "info", "third")
    r = run("wait", "B1", "--timeout", "5", "--kind", "answer")
    check("kind filter wakes past another kind, in order", r.returncode == 0 and "first" in r.stdout and "second" in r.stdout
          and r.stdout.index("first") < r.stdout.index("second") and "third" not in r.stdout)
    r = run("read", "B1")
    check("later message kept unread", "third" in r.stdout and "first" not in r.stdout)
    check("ring without address", "ring=no-address" in run("send", "X", "--ring", "hi").stdout)
    print("SELFTEST PASS (send, refuse long/bad, peek, read, wait timeout, wait wakes on send, waiter skips the ring, "
          "kind filter keeps order and is never blocked by another kind, ring needs an address)")
    return 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["selftest"]:
        return selftest()
    ap = argparse.ArgumentParser(prog="orch mail")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send")
    s.add_argument("to")
    s.add_argument("text", nargs="+")
    s.add_argument("--from", dest="sender", default=os.environ.get("ORCH_ROW") or "operator")
    s.add_argument("--kind", default="info")
    s.add_argument("--ref", default="")
    s.add_argument("--ring", action="store_true")
    w = sub.add_parser("wait")
    w.add_argument("me")
    w.add_argument("--timeout", type=int, default=3600)
    w.add_argument("--kind", default="")
    r = sub.add_parser("read")
    r.add_argument("me")
    r.add_argument("--peek", action="store_true")
    i = sub.add_parser("inbox")
    i.add_argument("me", nargs="?")
    g = sub.add_parser("register")
    g.add_argument("name")
    g.add_argument("target")
    a = ap.parse_args(argv)
    return {"send": cmd_send, "wait": cmd_wait, "read": cmd_read, "inbox": cmd_inbox, "register": cmd_register}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
