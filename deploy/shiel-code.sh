#!/usr/bin/env bash
# Qwen Code daemon for Shiel's Code mode (systemd unit shiel-code, or launchd local.shiel.code).
# Loopback only, bearer token required. Projects come from $QWEN_HOME/projects.json; Settings → Code in
# Shiel edits that file and restarts this service.
#
# Overrides (environment): QWEN_HOME (default ~/.config/qwen-code), SHIEL_CONFIG_DIR (~/.config/shiel,
# or ~/.config/qwen4 on an install from before the rename),
# QWEN_BIN (the qwen executable; default: ~/.local/share/qwen-code/node_modules/.bin/qwen, else qwen on PATH),
# QWEN_CODE_PORT (4170).
#
# Sandbox (macOS, off by default): with "code_sandbox": {"daemon": true} in webui.json the daemon runs
# inside a Seatbelt profile from shiel/code/code_sandbox.py - writes only to the projects, QWEN_HOME and its temp
# folder; the rest of the home folder hidden except toolchains; keys, browser profiles and Shiel's own
# config and data denied. Network stays open. It is one process for every user and project, so it
# can't keep one project's session out of another project: per-session isolation needs the ACP agents.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
export QWEN_HOME=${QWEN_HOME:-$HOME/.config/qwen-code}
base=${XDG_CONFIG_HOME:-$HOME/.config}
cfg=${SHIEL_CONFIG_DIR:-${QWEN4_CONFIG_DIR:-}}
if [[ -z $cfg ]]; then
  cfg=$base/shiel
  if [[ ! -d $cfg && -d $base/qwen4 ]]; then cfg=$base/qwen4; fi
fi
# The model key, for Qwen Code's settings.json (envKey SHIEL_MODEL_KEY; QWEN4_API_KEY in older settings)
SHIEL_MODEL_KEY=$(head -n1 "$cfg/api-key"); export SHIEL_MODEL_KEY
QWEN4_API_KEY=$SHIEL_MODEL_KEY; export QWEN4_API_KEY
QWEN_SERVER_TOKEN=$(head -n1 "$QWEN_HOME/server-token"); export QWEN_SERVER_TOKEN
# GitHub plugin: a token you create yourself (fine-grained, only the repos you want), one line in this file
if [[ -f $QWEN_HOME/github-token ]]; then
  GITHUB_PERSONAL_ACCESS_TOKEN=$(head -n1 "$QWEN_HOME/github-token"); export GITHUB_PERSONAL_ACCESS_TOKEN
fi
# systemd --user and launchd start with a minimal PATH; add user Node toolchains (same order as
# hostos.node_dirs(): nvm default/newest, fnm, volta, mise, asdf, ~/.local/bin) so qwen finds Node 20+.
extra_path=$(python3 -I -c '
import os, sys
sys.path.insert(0, sys.argv[1])
import hostos
print(os.pathsep.join(hostos.node_dirs()))
' "$here/.." 2>/dev/null || true)
if [[ -n $extra_path ]]; then
  export PATH="$extra_path:$PATH"
fi
bin=${QWEN_BIN:-$HOME/.local/share/qwen-code/node_modules/.bin/qwen}
[[ -x $bin ]] || bin=$(command -v qwen) || { echo "qwen not found: install Qwen Code or set QWEN_BIN" >&2; exit 1; }

projects=()   # (a read loop, not mapfile: macOS ships bash 3.2)
while IFS= read -r line; do [[ -n $line ]] && projects+=("$line"); done < <(python3 -I -c '
import json, os
home = os.environ["QWEN_HOME"]
try:
    ps = json.load(open(os.path.join(home, "projects.json")))
except Exception:
    ps = []
ps = [os.path.expanduser(p) for p in ps if isinstance(p, str) and os.path.isdir(os.path.expanduser(p))]
print("\n".join(ps))
')
# No projects yet (people add their own folders): the daemon still starts, in an empty private folder
# that is never a project, and Code mode restarts it once a project is added.
if (( ${#projects[@]} == 0 )); then
  mkdir -p "$QWEN_HOME/no-project"
  projects=("$QWEN_HOME/no-project")
fi
args=()
for p in "${projects[@]}"; do args+=(--workspace "$p"); done
sandbox=()
want=$(python3 -I -c '
import json, os, sys
p = os.environ.get("SHIEL_WEBUI_CONFIG") or os.environ.get("QWEN4_WEBUI_CONFIG") or os.path.join(sys.argv[1], "webui.json")
try:
    s = json.load(open(p)).get("code_sandbox")
except Exception:
    s = None
print("1" if isinstance(s, dict) and s.get("daemon") is True else "0")
' "$cfg")
if [[ $want == 1 ]]; then
  # Shiel's venv python when there is one (the system python3 may be older than 3.11). The helper's
  # output goes to a file first: a failure inside `< <(...)` is invisible to set -e, and a crash must
  # not read as "this computer has no sandbox" and start the daemon unsandboxed.
  py=python3
  [[ -x $here/../venv/bin/python ]] && py=$here/../venv/bin/python
  sbout=$(mktemp "${TMPDIR:-/tmp}/shiel-sandbox.XXXXXX")
  if ! "$py" -I "$here/../shiel/code/code_sandbox.py" daemon "$QWEN_HOME" "${QWEN_CODE_PORT:-4170}" "${projects[@]}" >"$sbout"; then
    rm -f "$sbout"
    echo "code_sandbox.daemon is on, but the sandbox helper failed: not starting the daemon without a sandbox" >&2
    exit 1
  fi
  while IFS= read -r -d '' a; do sandbox+=("$a"); done <"$sbout"
  rm -f "$sbout"
  if (( ${#sandbox[@]} )); then export TMPDIR=$QWEN_HOME/tmp; else
    echo "code_sandbox.daemon is on, but this computer has no sandbox: starting without one" >&2; fi
fi
cd "${projects[0]}"
exec ${sandbox[@]+"${sandbox[@]}"} "$bin" serve --port "${QWEN_CODE_PORT:-4170}" --no-web --require-auth "${args[@]}"
