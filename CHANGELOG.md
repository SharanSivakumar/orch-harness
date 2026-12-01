# Changelog

All notable changes to `orch-harness`. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## 2.1.0 — 2026-12-01

Operator surfaces, quieter pages, and sturdier sessions. Every addition is off or
neutral by default; existing `orch.yaml` files load unchanged.

### Added

- **Monitor**: a boxed, read-only status view that fills the terminal (running
  rows with lane, state, executor, model, uptime, idle time, attempt and leases;
  needs-you, held-up, phases, schedule, mail and a SESSIONS panel). No default
  sessions: without a `monitor:` block the panel says none are configured.
- **Short digest and quiet mode** (`digest.max_chars`, `digest.quiet`,
  `digest.heartbeat`): a one-line `OK` / `TUNE IN` verdict on the phone, the full
  digest still written to disk, an immediate message only when the reasons change.
- **Mail** (`orch mail`): one-line messages between rig sessions by file, with a
  blocking wait and an optional doorbell. `orch handover <id> "why"` lets a long
  row ask to be requeued uncharged.
- **Lane policy**: `scheduler.lane_priority` orders dispatch and the lease queue;
  a round's `idle:` and `blocked:` keys overlay the rig's blocks for that round.
- **Leases**: waiters are served in order (a ticket queue per resource) and every
  wait is logged.
- **Executor readiness** (`lib/ready.py`): a row is dispatched only to an executor
  that can run it; paste-kick executors (`executors.paste_kick`, `paste_ready`)
  start plain and get the kick pasted once their ready marker shows.
- **Session isolation**: a launched session cannot reach the rig's tmux server
  through an inherited `$TMUX`; a rig may run on its own named server
  (`project.tmux_socket`). `executors.kill_by_pid` stops OpenCode-shaped rows
  whose processes detach, and spares a helper serving a client outside the row.
- **Guard**: `guard.machine_written` lists protected files the rig's own tools
  write; `orch guard note <path>` records them, refused inside every session.
- **Engine**: a configurable rate-limit resume interval with per-session jitter
  (`limit_resume_secs`, `limit_resume_jitter_secs`); a content-idle continue nudge
  for panes whose only change is a ticking timer; the metric line keeps every
  accept in a FIFO list instead of overwriting one pending trigger.
- **Steward**: closed inbox items are marked `[DONE …]`; `orch steward inbox sync`
  backfills older ones. `prompts.rulings: index` inlines one line per binding
  ruling instead of its full text.

### Fixed

- `orch revert`: memfd seal constants fall back to their fixed Linux values when a
  Python build omits them from `fcntl`.
- A kind-filtered mail wait wakes past an older message of another kind.

## 2.0.0 — 2026-10-26

The single-engine release. v1 ran one bash watcher per lane and trusted any
sentinel it saw. v2 replaces that with one Python engine, judged claims, and an
optional autonomy layer. Every v1 queue, sentinel and control file is read as-is;
`docs/MIGRATION.md` is the upgrade path.

### Added

- **One engine per rig** (`lib/engine.py`): dependency-aware scheduling, hot
  reload of `orch.yaml`, a heartbeat and a single-instance lock, per-executor
  and RAM/disk capacity admission, resource slots, priorities and a window
  reaper.
- **Judged claims**: stop lines, `PROGRESS.md`, acceptance probes and commit
  checks run on every close path; a claim must be **accepted** before dependents
  start. Optional independent review on a different executor, with review maps,
  reject handling and plan review (`orch preflight --review`).
- **Rounds, archive and goals**: `orch round …`, a goal metric with an
  instrument-aware scoreboard, a stall rule, lane archive and round reviews.
- **Decisions without bloat**: `orch gd` allocates ruling ids under a lock,
  builds a live digest, and inlines only the rulings a PLAN names.
- **Telemetry**: append-only `state/attempts.jsonl`; `orch report` turns it into
  attempts, redone hours, rejects and no-op rows.
- **Autonomy (all opt-in)**: the Steward lane (incidents, engine-checked actions,
  inbox, revert), `orch digest`, systemd user units with a dead-man timer,
  executor health breakers and the spend governor with the OpenCode meter.
- **Adaptive plans**: phases and caps, course loops, checkpoint judges, replans,
  session-round loops and the bar pin.
- **Guard and capabilities**: convention-derived allowlists, hunk-by-hunk shared
  paths, pair leases, protected paths, the capability/ancestry check and
  engine-mediated queue edits (`orch row add`).
- **Operator surfaces**: `orch monitor` (read-only quick view), a dashboard with
  `current` / `focused` / `full` views, `orch why`, `orch report`, the Telegram
  bot and paged answers.
- **Test suites** for the engine, guard, decisions, setup, pages, isolation and
  the autonomy drills, all on private tmux servers with the `mock` executor.
- **`strict` preset**: a guarded starting point with a never-open clause,
  doctrine placeholders and safe defaults.

### Changed

- `orch start` now brings up one engine; lanes are enabled with
  `control/RUN_<lane>`.
- The queue gained metadata extras (`res`, `review`, `reviewer`, `timeout`,
  `prio`, `accept`, `preflight`, `rearm`, `gate_kind`, `needs`).
- The dashboard's compact view is the default in short terminals; the events
  footer renders a row instead of an empty table.
- Work orders are re-rendered at every dispatch unless hand-edited.

### Removed

- Per-lane bash watchers (`lib/orchestrator_core.sh`).
- The bundled adapter set is trimmed to Claude, Codex, Gemini, OpenCode and
  manual; a project may add its own adapter under `lib/adapters/`.
- Project-specific template presets. The framework ships mechanism only; a
  project keeps its doctrine in `templates/presets/<name>/` or its own
  `prompts/`.

## 1.0.0 — 2026-10-09

Initial public release: multi-lane watchers, visible tmux sessions, the sentinel
contract, the guard allowlist and shared-path staging, leases, the dashboard and
monitor, the Telegram status bot, and the `strict` preset concept.
