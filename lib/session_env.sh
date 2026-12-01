#!/usr/bin/env bash
# session_env.sh — the environment a launched session starts with.
#
#   . lib/session_env.sh; orch_strip_session_env      remove the names from this shell (lib/launch.sh does this)
#   lib/session_env.sh -- <command> [args...]          remove them, then exec the command (a launcher's wrapper)
#
# Always removed: TMUX and TMUX_PANE. tmux obeys an inherited $TMUX over TMUX_TMPDIR and over everything else but
# -L/-S, so a session's bare `tmux kill-server` (a test's cleanup, a sandbox) would reach the server the session runs
# on and take every session with it. Without $TMUX a bare tmux reaches the default server of its TMUX_TMPDIR, which
# is not the rig's own named server (project.tmux_socket). The framework's own tmux calls name the server
# explicitly (lib/tmuxio.py, ORCH_TMUX_SOCKET) and never need $TMUX.
#
# Also removed: every name matching a glob in $ORCH_SESSION_ENV_STRIP (orch.yaml project.session_env_strip; unset:
# the default below) — the rig's paging credentials. `orch notify` reads them from watchdog.env_file, so paging from
# a session still works; a product test or tool run by a session no longer finds them and cannot page the owner.
ORCH_SESSION_ENV_STRIP_DEFAULT='STATUS_BOT_* TELEGRAM_* *THREAD_ID*'

orch_strip_session_env() {
  local v g
  local -a globs
  read -r -a globs <<<"${ORCH_SESSION_ENV_STRIP-$ORCH_SESSION_ENV_STRIP_DEFAULT}"
  unset TMUX TMUX_PANE
  for v in $(compgen -e); do
    for g in "${globs[@]}"; do
      # shellcheck disable=SC2053
      if [[ $v == $g ]]; then unset "$v"; break; fi
    done
  done
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  [[ ${1:-} == -- ]] && shift
  (( $# )) || { echo "usage: session_env.sh -- <command> [args...]" >&2; exit 2; }
  orch_strip_session_env
  exec "$@"
fi
