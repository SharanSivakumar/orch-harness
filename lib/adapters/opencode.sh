#!/usr/bin/env bash
# OpenCode adapter (junior tier). Starts a visible OpenCode TUI. An executor in
# executors.paste_kick is started PLAIN: the engine pastes prompts/<id>.kick.txt into the
# pane once the TUI's ready marker (executors.paste_ready.<executor>) shows. Every other
# executor gets the launch prompt with --prompt, which the TUI submits by itself.
# on v2.4.3 a --prompt start opens on the unavailable free model and the row dies
# at its first message; the same start without --prompt runs the configured model, and a
# pasted kick answers on it.
#
# The launch prompt is the row's kick text (prompts/<id>.kick.txt) when the
# executor is listed in executors.arg_kick — a short pointer at the work order
# that can carry executor-specific binding lines (_KICK_OPENCODE.txt) — and the
# full work order otherwise. The kick is rewritten at every dispatch, so a kick
# left by an earlier executor of the same row is never what gets submitted.
#
# Model: never chosen here for the base executor. OpenCode runs its own configured default
# model (the Owner's OpenCode config, 2026-10-20) — no -m, so executors.models.opencode and
# executors.models.opencode_provider are ignored (orch lint warns), and so is any
# control/OPENCODE_MODEL_<id> file. A rig-local OPENCODE_CONFIG must not set "model".
# The TUI has no --model flag (only `opencode run` has; measured on v2.0.32: the TUI prints its
# help and exits). An executor VARIANT (executors.variants.<name>.model: provider/model) sets
# ORCH_VARIANT_MODEL, and this adapter passes it as OPENCODE_CONFIG_CONTENT={"model": …}, the
# inline config OpenCode layers over every config file (measured: the TUI then shows that model).
# An OPENCODE_CONFIG_CONTENT already in the environment (a variant's env) is left alone.
#
# The session approves its own tool calls (--auto approves everything the
# OpenCode config does not explicitly deny), like the gemini
# rows. Deny rules, share and autoupdate belong in a rig-local OpenCode config,
# set by a launcher (executors.bin.opencode) that exports OPENCODE_CONFIG.
#
# Readiness (lib/ready.py): `opencode.sh ready <executor>`, run in the executor's launch environment, exits 0
# when the model a row would run is reachable, else 3 (the pinned model's provider has no credential) or 4 (the
# credential list could not be read), with one line naming the cause. The pinned model is the one this adapter
# would hand OpenCode: OPENCODE_CONFIG_CONTENT's "model", else the variant's model; with neither, OpenCode's own
# default runs and the answer is ready (today's path). Credentials are read as NAMES only, from `opencode auth list`
# (measured on v2.4.3, not a tty: one line per credential, "<provider name>  <label>  <kind>"); the label is never
# printed, no auth file is opened and nothing logs in.
# orch-adapter: answers ready
set -u
bin="${ORCH_BIN_OPENCODE:-opencode}"
if [[ ${1:-} == ready ]]; then
  model=""
  if [[ -n ${OPENCODE_CONFIG_CONTENT:-} ]]; then
    model=$(python3 -c 'import json,os
try: c=json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
except Exception: c={}
print(c.get("model","") if isinstance(c,dict) else "")' 2>/dev/null) || model=""
  fi
  [[ -z $model ]] && model=${ORCH_VARIANT_MODEL:-}
  if [[ -z $model ]]; then echo "ready: no pinned model (OpenCode's own default)"; exit 0; fi
  prov=${model%%/*}
  if [[ $prov == "$model" ]]; then echo "ready: model '$model' names no provider (OpenCode resolves it)"; exit 0; fi
  names=$(NO_COLOR=1 timeout "${ORCH_READY_TIMEOUT:-20}" "$bin" auth list </dev/null 2>/dev/null) \
    || { echo "not ready: cannot read OpenCode's credential list (\`opencode auth list\` failed)"; exit 4; }
  if printf '%s\n' "$names" | python3 -c 'import re,sys
want=re.sub(r"[^a-z0-9]","",sys.argv[1].lower())
for ln in sys.stdin:
    ln=re.sub(r"\x1b\[[0-9;]*[A-Za-z]","",ln)
    ln=re.sub(r"^[\s\u2500-\u257f\u25cb-\u25cf\u25c6\u25c7]+","",ln.rstrip("\n"))
    name=re.split(r"\s{2,}|\t",ln.strip())[0] if ln.strip() else ""
    if name and re.sub(r"[^a-z0-9]","",name.lower())==want: sys.exit(0)
sys.exit(1)' "$prov"; then
    echo "ready: provider '$prov' has a credential"; exit 0
  fi
  echo "not ready: provider '$prov' of the pinned model $model has no credential in \`opencode auth list\` (a login is the Owner's)"
  exit 3
fi
id=$1 x=$2 order=$3
prompt=$order
kick="$ORCH_INSTANCE/prompts/$id.kick.txt"
if [[ " ${ORCH_ARG_KICK:-} " == *" $x "* && -s $kick ]]; then prompt=$kick; fi
flags="${ORCH_OPENCODE_FLAGS:---auto}"
if [[ -n ${ORCH_VARIANT_MODEL:-} && -z ${OPENCODE_CONFIG_CONTENT:-} ]]; then
  OPENCODE_CONFIG_CONTENT=$(python3 -c 'import json,sys; print(json.dumps({"model": sys.argv[1]}))' "$ORCH_VARIANT_MODEL") \
    || { echo "[orch] cannot build the variant model config" >&2; exit 2; }
  export OPENCODE_CONFIG_CONTENT
fi
eval "extra=(${ORCH_EXTRA_ARGS:-})"
# a paste_kick executor is started without --prompt — the engine pastes the kick into the pane
# once the TUI is ready. The engine decides on the REAL executor name (ORCH_EXECUTOR for a variant,
# which launch.sh hands this adapter under its base's name), so the check uses that too.
exec_name=${ORCH_EXECUTOR:-$x}
if [[ " ${ORCH_PASTE_KICK:-} " == *" $exec_name "* ]]; then
  # shellcheck disable=SC2086
  exec "$bin" $flags "${extra[@]}"
fi
# shellcheck disable=SC2086
exec "$bin" $flags "${extra[@]}" --prompt "$(cat "$prompt")"
