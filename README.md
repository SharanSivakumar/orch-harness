# orch-harness

**Run a ladder of work across many AI agents in parallel — each one a visible
tmux window, each claim verified before anything that depends on it starts.**

[![CI](https://github.com/SharanSivakumar/orch-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/SharanSivakumar/orch-harness/actions/workflows/ci.yml)
[![release](https://img.shields.io/github/v/release/SharanSivakumar/orch-harness)](https://github.com/SharanSivakumar/orch-harness/releases)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A repo-agnostic orchestration rig for long-running agent work. A project brings
an `orch.yaml`, queue files and plans; this repository supplies the engine. Rows
are the unit of work — an id, its dependencies, a plan path, an executor. The
engine dispatches ready rows into named tmux windows, judges their close claims,
gets independent review where configured, and only then lets dependents run.

It is deliberately not a chat UI, a prompt library or a hosted service: it is the
scheduler, guard rails and paper trail around the agent CLIs you already use.

![orch monitor](docs/images/monitor.png)

Current release **2.1.0** ([CHANGELOG](CHANGELOG.md)); 2.0 stays on
[`legacy/v2.0`](https://github.com/SharanSivakumar/orch-harness/tree/legacy/v2.0).

## What it looks like

`orch monitor` — a one-second, read-only glance at a whole rig: running rows
with lane, executor, model, uptime and leases; what needs you; what is holding
progress; phases; the schedule; and the sessions named under `monitor:` in
`orch.yaml`.

`orch dashboard` — the compact default view; it adapts to short terminals.

![orch dashboard](docs/images/dashboard.png)

`orch dashboard focused --lane A` — one lane's ladder plus a live pane capture.

![orch dashboard focused](docs/images/dashboard-focused.png)

`orch status full` — the same resolved state without a TUI, for scripts and bots.

![orch status full](docs/images/status.png)

The screenshots come from a four-lane demo rig; every `queue_<L>.tsv` is a lane.

## Why it exists

1. **You cannot see them.** A headless batch says a row "finished"; it does not say the work is true. Here every session is a real tmux window.
2. **A bare sentinel is not success.** Claims are judged: stop lines, `PROGRESS.md`, acceptance probes, commits and protected paths, plus independent review where policy asks.
3. **A crash must not take the rig down.** Interrupted sessions are re-dispatched uncharged; dead windows are recorded; breakers stop a broken CLI.
4. **Halts should not need babysitting.** The optional Steward lane resolves halts, gates and rest states through logged, revertable actions.

The engine is one process per rig (`scheduler.tick_seconds`), not one watcher per
lane; config edits are picked up live.

## How a row runs

```mermaid
flowchart TD
  Q[queue_L.tsv] --> E{engine tick}
  E -->|deps accepted, gate open, capacity, RAM, disk, resource slots| T[tmux window named for the row]
  T --> X[executor: opus · sonnet · haiku · opencode · gemini · codex · manual · mock]
  X -->|writes PROGRESS.md, commits through the guard| D[orch done id summary]
  D --> C[close checks now: stop lines, progress, probe, commit]
  C -->|refused| F[fix and retry, block, or unblock]
  C -->|passes| R{review policy}
  R -->|none| A[ACCEPTED]
  R -->|review| V[rv-id-n on a different executor]
  V -->|ACCEPT| A
  V -->|REJECT| F
  A --> N[dependents may start · metric · window reaped]
```

A `BLOCKED` claim from a junior row gets an unblocker session (`ub-<id>-<n>`) that
fixes the plan, not the deliverable; a further block halts and pages you. A
`ROUTE_A` escalation always halts.

## Install and first rig

Requirements: `bash`, `tmux` ≥ 3, `python3` ≥ 3.10, `pyyaml`, `rich` for the TUI.

```bash
git clone https://github.com/SharanSivakumar/orch-harness.git ~/orch-harness
ln -s ~/orch-harness/bin/orch ~/.local/bin/orch
orch init ~/projects/my-rig/ORCH --name "My project" --session myrig
cd ~/projects/my-rig/ORCH
$EDITOR orch.yaml queue_A.tsv      # a lane, a few rows (below)
./orch lint && ./orch start        # validate, then bring the engine up
./orch monitor                     # watch it, read-only (Ctrl-C to leave)
```

Nothing is built and no daemon runs; `orch service install` adds systemd user
units for reboot survival. Keep instances outside the framework checkout —
`orch start` refuses a dirty framework tree. `tests/run_all.sh` stamps
`.tested/<commit>` on a clean tree.

For a guided setup, an agent follows
[`docs/SETUP_AGENT_GUIDE.md`](docs/SETUP_AGENT_GUIDE.md); for planning the work,
[`docs/PLANNING_AGENT_GUIDE.md`](docs/PLANNING_AGENT_GUIDE.md).

## The three paths

The most common setup mistake is collapsing these:

| Setting | What it is | Example |
|---|---|---|
| `instance` | the folder holding `orch.yaml`, state, control and prompts | `~/projects/my-rig/ORCH` |
| `project.workspace` | what queue plan paths and reports are relative to | `~/projects/my-rig` |
| `project.root` | every executor's working directory | `~/projects/app` |
| `guard.git_repo` | the repo the guard stages and commits into | `~/projects/my-rig` |

`root` and `git_repo` can differ: agents work from the code repo while plan and
report commits land in a docs repo.

## The queue and claims

`queue_<LANE>.tsv`, whitespace-separated, `#` comments:

```text
# id   deps     gate  executor  plan_path                    [extras]
setup  -        0     opus      PHASE_A/setup/PLAN.md
b0     setup    0     opencode  PHASE_A/b0/PLAN.md           res=db  prio=5
l1     b0       1     sonnet    PHASE_A/l1/PLAN.md           reviewer=opus  timeout=90
r1     l1,b0    0     opus      PHASE_A/r1/PLAN.md           PHASE_A/l1
```

- **deps** — ids in any lane, or `-`. A dep is met when it is **accepted**, never
  on a bare claim. Editing rows while the engine runs is safe and intended.
- **gate** — `1` parks the lane until `orch approve <id>`.
- **plan_path** — relative to the workspace; its directory becomes the allowlist.
- **extras** — `res`, `review`, `reviewer`, `timeout`, `prio`, `accept`,
  `preflight`, `rearm`, `gate_kind`, `needs`; the rest are allowlist paths.

A row closes with `orch done <id> "summary"` (or a verdict:
`--outcome go|nogo|held|fail|infeasible`), `orch blocked <id> "reason"` or
`orch escalate <id> "why"`; the status file is written only after the close
checks pass. A close is refused for a `STOP`/`REFUSED` line without a signed
ruling, a missing or stale `PROGRESS.md`, a placeholder summary, a failing
acceptance probe, or a change to a protected path. `orch guard allowlist <id>`
shows what a row may stage; `orch commit <id> -m "…" -- <paths>` stages just that.

A row's **flavor** (work order) is independent of its executor: `hard`, `jrdev`,
`codex`, `manual`. Work orders come from `prompts/` first, then `templates/`.
Starting points: [`docs/examples/opencode-only.yaml`](docs/examples/opencode-only.yaml),
[`docs/examples/mixed-tiers.yaml`](docs/examples/mixed-tiers.yaml) and
`templates/presets/strict/` (`orch init --preset strict`).

## Commands

```text
Rig      orch init | setup questions|apply|check | lint | preflight | start | pause | resume | stop
Surfaces orch status [full] | json | dashboard [current|focused|full] | monitor | attach | report
Rows     orch assign | assignments | approve | dispatch | reset | adopt | prompt | closecheck
Claims   orch done | blocked | escalate | verdict | rearm | handover
Queue    orch row add <lane> "<line>" "why" | row diff | row sync
Rounds   orch round … | archive … | score | gd next|index|digest|show|set-status|check
Guard    orch hold | commit | lease acquire|release | guard status|allowlist|protected|note
Mail     orch mail send|wait|read|inbox|register
Engine   orch engine status|stop|log|tick | migrate
Autonomy orch service | steward … | park|unpark | revert | why | executor … | spend … | phase … | digest | bot | notify
```

The full list is in `orch --help`.

## Configuration that matters

`orch.yaml` is re-read when it changes. Nothing is dispatched until a lane has
`control/RUN_<lane>` (or `RUN_ALL`).

```yaml
scheduler:
  mode: dag              # dag: declared deps only · serial: also waits for the row above
  tick_seconds: 15
  max_parallel: 8        # live sessions of every kind
  min_free_mb: 3072      # RAM admission
  lane_priority: [A, B]  # listed lanes dispatch and win leases first

close: {require_progress: true, require_commit: false, on_fail: redispatch, max_fail: 2}
review: {policy: all, default_reviewer: sonnet, require_different_executor: true}
executors: {default: opus, unblock_executor: sonnet,
            auto_unblock: [sonnet, gemini, opencode, codex]}
guard:
  shared_paths: [DECISIONS.md]
  resources: [git-lock]          # or {name: db, slots: 3, scope: host}
  protected_paths: []            # only an operator plan: commit may change
idle: {nudge_after: 1200, max_nudges: 2, block_after: 0}
```

Rounds, decisions, goals, telemetry, hooks, phases, Steward, spend, health and
service units are in [`docs/V3_DESIGN.md`](docs/V3_DESIGN.md); the setup
catalogue is [`templates/setup/questions.yaml`](templates/setup/questions.yaml).

### Optional autonomy (off by default)

`review.policy` (independent re-verification) · Steward lane (incidents, logged
undo-able actions, Owner inbox) · `orch digest` (twice-daily; short mode is one
`OK`/`TUNE IN` line) · `orch service install` (units + dead-man timer) · executor
health · spend governor · phases (row/ruling/day/loop caps) · course loops.

## Mail between sessions

Typing into a partner's pane lands mid-turn, is lost when the pane is busy, and
costs context on every later turn. `orch mail` replaces that with one-line
messages stored by file:

```bash
orch mail send lead --from row7 --kind ready --ref plans/row7/NOTES.md "row 7 is ready for review"
orch mail wait lead --kind ready,question        # background; blocks at no token cost
orch mail read lead                              # print unread mail and mark it read
orch mail inbox                                  # unread counts per recipient
```

A message is one line plus an optional `ref` read only if needed. `--ring` types
a one-line doorbell when no `wait` is live; never the message. The store is
`<instance>/state/mail/`. `orch handover <id> "why"` requeues a long row into a
fresh session, naming the plan's state file (`handover.max` must be > 0).

![orch mail](docs/images/mail.png)

## When a lane stops

| What you see | Meaning | What to do |
|---|---|---|
| `RUNNING <id>` | a session this rig dispatched holds the row | `orch attach` and watch |
| `QUIET <id>` | no output past the stall threshold | look at the pane; warned, never killed |
| `ORPHAN WINDOW '<id>'` | the window is not one this rig dispatched | close it, or `orch adopt <id>` |
| `BLOCKED` / `ROUTE_A` | the row stopped; an unblocker may own it | `orch why <id>`, then reset or answer the page |
| `GATED` | a hard gate waits | `orch approve <id>` |

`orch status` is authoritative; a halted banner with `engine down` under it is a
record of a past halt, not a live alarm.

## Testing and docs

```bash
tests/run_all.sh                 # every suite; stamps .tested/<commit> on a clean tree
tests/test_mock_cycle.sh         # guard, CLI, adapters; no engine
```

The suites build throwaway projects with their own git repo and tmux session and
run only the `mock` executor — no model, no network, no real rig.

| Read this | For |
|---|---|
| [`AGENTS.md`](AGENTS.md) | the repo's own agent guide |
| [`docs/SETUP_AGENT_GUIDE.md`](docs/SETUP_AGENT_GUIDE.md) | set up a rig with the Owner's answers |
| [`docs/PLANNING_AGENT_GUIDE.md`](docs/PLANNING_AGENT_GUIDE.md) | the contract for planning rows and rounds |
| [`docs/COURSE_LOOP.md`](docs/COURSE_LOOP.md) | correct course mid-round |
| [`docs/MIGRATION.md`](docs/MIGRATION.md) | move a v1 rig to the engine model |
| [`docs/V2_DESIGN.md`](docs/V2_DESIGN.md) / [`docs/V3_DESIGN.md`](docs/V3_DESIGN.md) | design, autonomy and drills |
| [`CHANGELOG.md`](CHANGELOG.md) | what changed in each release |

Mechanism, not doctrine: project rules live in a preset or an instance's
`prompts/`, never in `lib/`. Every behaviour change needs a test — see
[`CONTRIBUTING.md`](CONTRIBUTING.md). MIT licence, see [`LICENSE`](LICENSE).
