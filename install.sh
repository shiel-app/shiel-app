#!/usr/bin/env bash
# Shiel one-click bootstrap installer for macOS and Linux.
#
# Usage (one-line install, no sudo, no Homebrew, no Xcode required):
#   curl -fsSL https://raw.githubusercontent.com/shiel-app/shiel-app/main/install.sh | bash
#
# Flags:
#   --bootstrap-only   Install uv/Python/repo/venv and the `shiel` command, then exit (used by Shiel Desktop)
#   --skip-node        Skip bundling standalone Node.js 22 LTS on Linux
#   --no-open          Start the Setup Wizard without auto-opening a browser
#   --listen <addr>    Bind address for the Setup Wizard (e.g. 0.0.0.0 on a headless server)
#   --port <num>       Port for the Setup Wizard (default 8099)
#   --app-dir <path>   Install directory (default ~/.local/share/shiel-app)
#
# By default it installs the newest published release (the same channel `shiel update` follows):
# the newest stable tag, or the newest pre-release while only betas exist. If GitHub's release list
# can't be read it falls back to the tip of main and says so. SHIEL_REPO_BRANCH=<branch or tag>
# overrides this. Re-running it updates an existing install to that ref; venv, models, bin, data
# and jobs are kept.
set -euo pipefail

REPO_OWNER="${SHIEL_REPO_OWNER:-shiel-app}"
REPO_NAME="${SHIEL_REPO_NAME:-shiel-app}"
REPO_BRANCH="${SHIEL_REPO_BRANCH:-}"   # empty: the newest release tag (see resolve_default_ref)
APP_DIR="${SHIEL_APP_DIR:-$HOME/.local/share/shiel-app}"
LOCAL_BIN="$HOME/.local/bin"
ORIG_PATH="$PATH"   # before we prepend $LOCAL_BIN below: the shell-profile step needs the user's own PATH

EXPLICIT_APP_DIR=0
[[ -n "${SHIEL_APP_DIR:-}" ]] && EXPLICIT_APP_DIR=1
BOOTSTRAP_ONLY=0
SKIP_NODE=0
NO_OPEN=0
LISTEN="127.0.0.1"
PORT="8099"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bootstrap-only) BOOTSTRAP_ONLY=1; shift ;;
    --skip-node)      SKIP_NODE=1; shift ;;
    --no-open)        NO_OPEN=1; shift ;;
    --listen)         LISTEN="${2:?missing value for --listen}"; shift 2 ;;
    --port)           PORT="${2:?missing value for --port}"; shift 2 ;;
    --app-dir)        APP_DIR="${2:?missing value for --app-dir}"; EXPLICIT_APP_DIR=1; shift 2 ;;
    -h|--help)
      sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

say()  { printf '\n\033[1m==>\033[0m %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
fail() { printf '\n\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }

# The command that installs system packages $* on this Linux (Shiel never runs sudo itself).
pkg_install_cmd() {
  if command -v apt-get >/dev/null 2>&1; then echo "sudo apt install -y $*"
  elif command -v dnf >/dev/null 2>&1; then echo "sudo dnf install -y $*"
  elif command -v pacman >/dev/null 2>&1; then echo "sudo pacman -S --needed $*"
  elif command -v zypper >/dev/null 2>&1; then echo "sudo zypper install -y $*"
  else echo "install these with your package manager: $*"
  fi
}

# Stop with the exact command for any of the tools named in $* that are missing (Linux only; macOS ships them).
require_tools() {
  local missing=() t
  for t in "$@"; do command -v "$t" >/dev/null 2>&1 || missing+=("$t"); done
  [[ ${#missing[@]} -eq 0 ]] && return 0
  if [[ "$(uname -s)" == "Linux" ]]; then
    fail "Missing: ${missing[*]}. Run: $(pkg_install_cmd "${missing[@]}")   Then run the Shiel setup again."
  fi
  fail "Missing: ${missing[*]}. Install ${missing[*]} and run the Shiel setup again."
}

if [[ "$(uname -s)" == "Darwin" ]]; then
  export PATH="$LOCAL_BIN:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
else
  export PATH="$LOCAL_BIN:$HOME/.cargo/bin:$PATH"   # /usr/local/bin is already on a Linux PATH
fi
mkdir -p "$LOCAL_BIN"

# 1. Detect if we're already running from inside a local checkout of Shiel
SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi
USE_SCRIPT_DIR=0
# <!-- in-place-guard -->
# A ZIP unpacked in Downloads, Desktop or Documents is easy to move or delete, and macOS may deny
# background services access to it, so install to the default folder instead. A git checkout, an
# explicit --app-dir / SHIEL_APP_DIR, or SHIEL_INSTALL_IN_PLACE=1 keeps the old behavior.
in_place_is_fragile() {
  [[ "$(uname -s)" == "Darwin" ]] || return 1
  [[ -e "$1/.git" ]] && return 1
  [[ "${SHIEL_INSTALL_IN_PLACE:-}" == "1" ]] && return 1
  case "$1" in
    "$HOME/Downloads"|"$HOME/Downloads/"*|"$HOME/Desktop"|"$HOME/Desktop/"*|"$HOME/Documents"|"$HOME/Documents/"*) return 0 ;;
  esac
  return 1
}
# <!-- /in-place-guard -->
if [[ -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/server.py" && -f "$SCRIPT_DIR/setup_server.py" ]]; then
  if in_place_is_fragile "$SCRIPT_DIR"; then
    # An explicit install dir (--app-dir / SHIEL_APP_DIR) or the default is used instead of this folder.
    printf '    %s is easy to move or delete; installing to %s instead.\n' "$SCRIPT_DIR" "$APP_DIR" >&2
  else
    APP_DIR="$SCRIPT_DIR"
    USE_SCRIPT_DIR=1
  fi
fi
APP_DIR="${APP_DIR%/}"

# 1a. Serialize concurrent bootstraps of the same install dir. Shiel Desktop starts one in the
#     background while the Setup Wizard is already open; the wizard's "Prepare Shiel runtime" step
#     may start another. macOS has no `flock`, so take an atomic `mkdir` lock that records our PID.
#     A lock whose PID is gone (or that never got a PID within 15 s) is stale and is removed.
#     setup_apply.py reads the same files (keep the naming in sync with bootstrap_lock_paths()):
#       <parent>/.<name>.bootstrap.lock/pid   present while a bootstrap runs
#       <parent>/.<name>.bootstrap.status     "running <pid>" | "ok" | "fail <exit code>"
mkdir -p "$(dirname "$APP_DIR")"
LOCK_BASE="$(dirname "$APP_DIR")/.$(basename "$APP_DIR").bootstrap"
LOCK_DIR="$LOCK_BASE.lock"
STATUS_FILE="$LOCK_BASE.status"
LOCK_HELD=0
TMP_DIR=""

lock_is_stale() {
  local pid=""
  [[ -f "$LOCK_DIR/pid" ]] && pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
  if [[ -n "$pid" ]]; then
    if kill -0 "$pid" 2>/dev/null; then return 1; fi
    return 0
  fi
  local now mtime
  now="$(date +%s)"
  # GNU stat first: on Linux `stat -f` means "filesystem status" and prints several lines with exit 0 or 1.
  mtime="$(stat -c %Y "$LOCK_DIR" 2>/dev/null || stat -f %m "$LOCK_DIR" 2>/dev/null || echo "$now")"
  (( now - mtime > 15 ))
}

release_bootstrap_lock() {
  if [[ "$LOCK_HELD" == "1" ]]; then
    rm -rf "$LOCK_DIR"
    LOCK_HELD=0
  fi
}

on_exit() {
  local code=$?
  [[ -n "$TMP_DIR" ]] && rm -rf "$TMP_DIR"
  if [[ "$LOCK_HELD" == "1" ]]; then
    if [[ "$code" != "0" ]]; then
      printf 'fail %s\n' "$code" > "$STATUS_FILE" 2>/dev/null || true
    fi
    release_bootstrap_lock
  fi
}
trap on_exit EXIT

WAITED_FOR_OTHER=0
while ! mkdir "$LOCK_DIR" 2>/dev/null; do
  if lock_is_stale; then
    rm -rf "$LOCK_DIR"
    continue
  fi
  if [[ "$WAITED_FOR_OTHER" == "0" ]]; then
    say "Waiting for another Shiel setup step that is preparing $APP_DIR"
    WAITED_FOR_OTHER=1
  fi
  sleep 0.5
done
echo "$$" > "$LOCK_DIR/pid"
LOCK_HELD=1
PREV_STATUS="$(cat "$STATUS_FILE" 2>/dev/null || true)"
printf 'running %s\n' "$$" > "$STATUS_FILE"

if [[ "$WAITED_FOR_OTHER" == "1" && "$BOOTSTRAP_ONLY" == "1" && "$PREV_STATUS" == "ok" && -x "$APP_DIR/venv/bin/python" ]]; then
  echo "ok" > "$STATUS_FILE"
  release_bootstrap_lock
  note "Shiel runtime was already prepared at $APP_DIR"
  exit 0
fi

# Top-level entries of $APP_DIR that hold what Shiel made at run time, never replaced by an update:
# the Python environment, bundled Node.js, GPU runtimes, inference engines, downloaded models,
# llama.cpp binaries, chat data and jobs.
is_runtime_entry() {
  case "$1" in
    ""|.|..|*/*|venv|.venv|models|bin|data|jobs|logs|node_modules|node|runtimes|engines|.shiel-ref|.shiel-files) return 0 ;;
  esac
  return 1
}

# Bring a git checkout to $REPO_BRANCH (a branch or a tag). Installer-made clones are shallow and,
# once pinned to a tag, detached, so `git pull` can't move them: fetch the ref and check it out.
# A checkout with local changes, or a full clone on some other branch, is left as it is.
update_git_checkout() {
  local cur shallow
  if [[ -n "$(git -C "$APP_DIR" status --porcelain --untracked-files=no 2>/dev/null)" ]]; then
    note "$APP_DIR has local changes; leaving it as it is."
    return 1
  fi
  shallow="$(git -C "$APP_DIR" rev-parse --is-shallow-repository 2>/dev/null || echo false)"
  if [[ "$shallow" == "true" ]]; then
    git -C "$APP_DIR" fetch --depth 1 origin "$REPO_BRANCH" || { note "Could not fetch $REPO_BRANCH; continuing with local copy."; return 1; }
  else
    git -C "$APP_DIR" fetch origin "$REPO_BRANCH" || { note "Could not fetch $REPO_BRANCH; continuing with local copy."; return 1; }
  fi
  cur="$(git -C "$APP_DIR" symbolic-ref -q --short HEAD 2>/dev/null || true)"
  if [[ "$cur" == "$REPO_BRANCH" && "$shallow" != "true" ]]; then
    git -C "$APP_DIR" merge --ff-only FETCH_HEAD || { note "Could not fast-forward $cur; continuing with local copy."; return 1; }
  elif [[ "$cur" == "$REPO_BRANCH" ]]; then
    git -C "$APP_DIR" reset -q --hard FETCH_HEAD || return 1
  elif [[ -z "$cur" || "$shallow" == "true" ]]; then
    git -C "$APP_DIR" checkout -q --detach FETCH_HEAD || { note "Could not check out $REPO_BRANCH; continuing with local copy."; return 1; }
  else
    note "$APP_DIR is on branch $cur; not switching it to $REPO_BRANCH."
    return 1
  fi
}

# curl with retries for flaky networks (--retry-all-errors needs curl 7.71+; older curls get --retry only).
CURL_RETRY=(--retry 5 --retry-delay 3)

# Pick the ref to install when SHIEL_REPO_BRANCH is unset. <!-- default-ref -->
# GitHub's /releases/latest skips pre-releases, so read the releases list (newest first) and take the
# first stable v<X.Y.Z> tag, else the first pre-release tag. No jq: tag_name values are pulled out of
# the JSON with grep/sed. Falls back to main when the lookup fails or finds no usable tag.
resolve_default_ref() {
  [[ -n "$REPO_BRANCH" ]] && return 0
  local json tags tag
  json="$(curl -fsSL --max-time 20 "${CURL_RETRY[@]}" -H 'Accept: application/vnd.github+json' \
    "https://api.github.com/repos/${REPO_OWNER}/${REPO_NAME}/releases?per_page=20" 2>/dev/null)" || json=""
  tags="$(printf '%s' "$json" | tr ',' '\n' | sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\(v[0-9][0-9.]*\(-[0-9A-Za-z.]*\)\{0,1\}\)".*/\1/p')"
  tag="$(printf '%s\n' "$tags" | grep -E '^v[0-9]+(\.[0-9]+)*$' | head -n 1 || true)"
  [[ -n "$tag" ]] || tag="$(printf '%s\n' "$tags" | grep -E '^v[0-9]' | head -n 1 || true)"
  if [[ -n "$tag" ]]; then
    REPO_BRANCH="$tag"
    note "Installing the newest release, $tag."
  else
    REPO_BRANCH="main"
    note "Could not read the release list from GitHub; installing the latest development version (main) instead."
  fi
}
# <!-- /default-ref -->
if curl --help all 2>/dev/null | grep -q -- '--retry-all-errors'; then CURL_RETRY+=(--retry-all-errors); fi

# Download $REPO_BRANCH as an archive and put its code into $APP_DIR. On an existing install the
# code from the old archive (listed in .shiel-files) and the new one is replaced; runtime folders
# and anything else Shiel didn't ship stay.
install_archive() {
  local tar_url extracted name
  require_tools curl tar
  TMP_DIR="$(mktemp -d)"
  tar_url="https://github.com/${REPO_OWNER}/${REPO_NAME}/archive/${REPO_BRANCH}.tar.gz"   # a branch or a tag
  note "Fetching $tar_url"
  curl -fsSL "${CURL_RETRY[@]}" "$tar_url" -o "$TMP_DIR/shiel.tar.gz" || fail "Could not download Shiel ($REPO_BRANCH) from GitHub."
  mkdir "$TMP_DIR/src"
  tar -xzf "$TMP_DIR/shiel.tar.gz" -C "$TMP_DIR/src"
  extracted="$(find "$TMP_DIR/src" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  [[ -n "$extracted" && -f "$extracted/server.py" ]] || fail "Downloaded archive did not contain Shiel."
  mkdir -p "$APP_DIR"
  if [[ -f "$APP_DIR/server.py" ]]; then
    {
      ls -A "$extracted"
      if [[ -f "$APP_DIR/.shiel-files" ]]; then cat "$APP_DIR/.shiel-files"; fi
    } | sort -u | while IFS= read -r name; do
      is_runtime_entry "$name" && continue
      rm -rf "${APP_DIR:?}/$name"
    done
  fi
  cp -R "$extracted"/. "$APP_DIR"/
  ls -A "$extracted" > "$APP_DIR/.shiel-files"
  rm -rf "$TMP_DIR"
  TMP_DIR=""
}

if [[ "$USE_SCRIPT_DIR" == "1" ]]; then
  say "Using Shiel folder at $APP_DIR"
else
  resolve_default_ref
  # Avoid triggering macOS's Xcode Command Line Tools dialog on bare `git` stubs
  HAS_REAL_GIT=0
  if command -v git >/dev/null 2>&1; then
    if [[ "$(uname -s)" != "Darwin" ]] || xcode-select -p >/dev/null 2>&1; then
      HAS_REAL_GIT=1
    fi
  fi

  CODE_UPDATED=1
  if [[ -d "$APP_DIR/.git" && "$HAS_REAL_GIT" == "1" ]]; then
    say "Updating Shiel in $APP_DIR to $REPO_BRANCH"
    update_git_checkout || CODE_UPDATED=0
  elif [[ "$HAS_REAL_GIT" == "1" && ! -d "$APP_DIR" ]]; then
    say "Downloading Shiel into $APP_DIR"
    git clone --depth 1 --branch "$REPO_BRANCH" "https://github.com/${REPO_OWNER}/${REPO_NAME}.git" "$APP_DIR"
  elif [[ -d "$APP_DIR/.git" ]]; then
    note "$APP_DIR is a git checkout but git isn't available; leaving it as it is."
    CODE_UPDATED=0
  else
    if [[ -f "$APP_DIR/server.py" ]]; then
      say "Updating Shiel in $APP_DIR to $REPO_BRANCH"
    else
      say "Downloading Shiel into $APP_DIR"
    fi
    install_archive
  fi
  if [[ "$CODE_UPDATED" == "1" ]]; then
    printf '%s\n' "$REPO_BRANCH" > "$APP_DIR/.shiel-ref"   # the branch or tag this install came from
  fi
  note "Shiel $(cat "$APP_DIR/VERSION" 2>/dev/null || echo '(unknown version)') in $APP_DIR"
fi

# 2. Ensure uv (standalone Python manager, no sudo) or Python 3.11+
UV_BIN="$(command -v uv || true)"
if [[ -z "$UV_BIN" && -x "$LOCAL_BIN/uv" ]]; then
  UV_BIN="$LOCAL_BIN/uv"
fi

if [[ -z "$UV_BIN" ]] && command -v curl >/dev/null 2>&1; then
  say "Installing uv (fast Python runtime manager, no sudo)"
  UV_LOG="$(mktemp 2>/dev/null || echo /dev/null)"
  UV_OK=0
  for _try in 1 2 3; do
    if curl -LsSf "${CURL_RETRY[@]}" https://astral.sh/uv/install.sh 2>"$UV_LOG" | env UV_INSTALL_DIR="$LOCAL_BIN" UV_NO_MODIFY_PATH=1 sh >>"$UV_LOG" 2>&1; then
      UV_OK=1
      break
    fi
    sleep 3
  done
  if [[ "$UV_OK" == "1" ]]; then
    if [[ -x "$LOCAL_BIN/uv" ]]; then
      UV_BIN="$LOCAL_BIN/uv"
    fi
  else
    note "Could not install uv; falling back to system Python 3.11+. Reason: $(tail -n 3 "$UV_LOG" 2>/dev/null | tr '\n' ' ')"
  fi
  [[ "$UV_LOG" == "/dev/null" ]] || rm -f "$UV_LOG"
fi

# 3. Create venv & install Python dependencies
VENV_DIR="$APP_DIR/venv"
VENV_PY="$VENV_DIR/bin/python"

say "Setting up Shiel's private Python environment"
if [[ -n "$UV_BIN" ]]; then
  if [[ ! -x "$VENV_PY" ]]; then
    "$UV_BIN" venv --python 3.12 "$VENV_DIR" || fail "uv could not set up Python 3.12 (it downloads it from github.com; check the internet connection and re-run)."
  fi
  "$UV_BIN" pip install --python "$VENV_PY" -r "$APP_DIR/requirements.txt" || fail "Could not install Shiel's Python packages (check the internet connection and re-run)."
else
  SYS_PY=""
  for cand in python3.12 python3.11 python3; do
    if command -v "$cand" >/dev/null 2>&1; then
      # macOS ships a /usr/bin/python3 stub that opens the Command Line Tools installer popup.
      if [[ "$(uname -s)" == "Darwin" && "$(command -v "$cand")" == "/usr/bin/python3" ]] && ! xcode-select -p >/dev/null 2>&1; then
        continue
      fi
      if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        SYS_PY="$(command -v "$cand")"
        break
      fi
    fi
  done
  if [[ -z "$SYS_PY" ]]; then
    if [[ "$(uname -s)" == "Linux" ]]; then
      fail "Python 3.11+ was not found and uv could not be installed (is curl installed and the internet reachable?). Run: $(pkg_install_cmd python3 python3-venv python3-pip curl)   Then run the Shiel setup again."
    fi
    fail "Python 3.11+ was not found and uv could not be installed. Install Python 3.12 from python.org and re-run."
  fi
  if [[ ! -x "$VENV_PY" ]]; then
    # Debian and Ubuntu ship python3 without venv/ensurepip: catch that before `-m venv` leaves a half-made venv.
    if ! "$SYS_PY" -c 'import ensurepip, venv' >/dev/null 2>&1 || ! "$SYS_PY" -m venv "$VENV_DIR"; then
      rm -rf "$VENV_DIR"
      if [[ "$(uname -s)" == "Linux" ]]; then
        fail "Python can't create a virtual environment here (ensurepip is missing). Run: $(pkg_install_cmd python3-venv python3-pip)   Then run the Shiel setup again."
      fi
      fail "Python at $SYS_PY can't create a virtual environment. Install Python 3.12 from python.org and re-run."
    fi
  fi
  "$VENV_PY" -m pip install --upgrade pip >/dev/null 2>&1 || true
  "$VENV_PY" -m pip install -r "$APP_DIR/requirements.txt" || fail "Could not install Shiel's Python packages (pip failed; check the internet connection)."
fi

# 3b. On Linux, bundle standalone Node.js 22 LTS into $APP_DIR/node (no sudo, works inside bwrap)
#     if no Node.js 20+ is already available. Mirrors how Comfy Desktop bundles its Node runtime
#     and avoids Ubuntu 24.04's older apt Node 18 and Snap's sandbox restrictions.
node_version_ok() {
  local nbin="$1" ver major
  [[ -x "$nbin" ]] || return 1
  ver="$("$nbin" -v 2>/dev/null || true)"
  major="${ver#v}"
  major="${major%%.*}"
  [[ "$major" =~ ^[0-9]+$ ]] && (( major >= 20 ))
}

bundle_linux_node() {
  local node_ver="${SHIEL_NODE_VERSION:-22.14.0}"
  local arch node_arch ext archive url sums_url expected actual tmp_node extracted
  [[ "$(uname -s)" == "Linux" ]] || return 0
  [[ "$SKIP_NODE" == "0" ]] || return 0
  if node_version_ok "$APP_DIR/node/bin/node"; then
    return 0
  fi
  if command -v node >/dev/null 2>&1 && node_version_ok "$(command -v node)"; then
    return 0
  fi
  command -v curl >/dev/null 2>&1 || return 0
  command -v tar >/dev/null 2>&1 || return 0

  arch="$(uname -m)"
  case "$arch" in
    x86_64|amd64)  node_arch="x64" ;;
    aarch64|arm64) node_arch="arm64" ;;
    *) return 0 ;;
  esac
  if command -v xz >/dev/null 2>&1; then
    ext="tar.xz"
  else
    ext="tar.gz"
  fi
  archive="node-v${node_ver}-linux-${node_arch}.${ext}"
  url="https://nodejs.org/dist/v${node_ver}/${archive}"
  sums_url="https://nodejs.org/dist/v${node_ver}/SHASUMS256.txt"

  say "Bundling standalone Node.js v${node_ver} into $APP_DIR/node (no sudo)"
  tmp_node="$(mktemp -d)"
  if ! curl -fsSL "${CURL_RETRY[@]}" "$sums_url" -o "$tmp_node/SHASUMS256.txt"; then
    note "Could not fetch Node.js checksums; skipping bundled Node.js (Code mode can install it later)."
    rm -rf "$tmp_node"
    return 0
  fi
  expected="$(awk -v f="$archive" '$2 == f {print $1; exit}' "$tmp_node/SHASUMS256.txt")"
  if [[ -z "$expected" ]] || ! curl -fsSL "${CURL_RETRY[@]}" "$url" -o "$tmp_node/$archive"; then
    note "Could not download Node.js v${node_ver}; skipping bundled Node.js."
    rm -rf "$tmp_node"
    return 0
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    actual="$(sha256sum "$tmp_node/$archive" | awk '{print $1}')"
    if [[ "$actual" != "$expected" ]]; then
      note "Node.js checksum mismatch; skipping bundled Node.js."
      rm -rf "$tmp_node"
      return 0
    fi
  fi
  mkdir -p "$tmp_node/out"
  if [[ "$ext" == "tar.xz" ]]; then
    tar -xJf "$tmp_node/$archive" -C "$tmp_node/out"
  else
    tar -xzf "$tmp_node/$archive" -C "$tmp_node/out"
  fi
  extracted="$(find "$tmp_node/out" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  if [[ -n "$extracted" && -x "$extracted/bin/node" ]]; then
    rm -rf "$APP_DIR/node"
    mv "$extracted" "$APP_DIR/node"
    note "Bundled Node.js v${node_ver} ready at $APP_DIR/node/bin/node"
  else
    note "Downloaded Node.js archive was incomplete; skipping."
  fi
  rm -rf "$tmp_node"
}

bundle_linux_node

# 4. Install the friendly `shiel` command into ~/.local/bin
say "Installing the 'shiel' command in $LOCAL_BIN/shiel"
cat > "$LOCAL_BIN/shiel" <<EOF
#!/usr/bin/env bash
exec "$VENV_PY" -I "$APP_DIR/shielctl.py" "\$@"
EOF
chmod +x "$LOCAL_BIN/shiel"

# Make `shiel` reachable from new terminals. <!-- path-setup -->
# Skipped when the user's own PATH (ORIG_PATH) already has $LOCAL_BIN. The profile is chosen from
# $SHELL and created if missing (a fresh Mac has no ~/.zshrc).
setup_shell_path() {
  case ":$ORIG_PATH:" in *":$LOCAL_BIN:"*) return 0 ;; esac
  local line='export PATH="$HOME/.local/bin:$PATH"' rc="" shname
  shname="$(basename "${SHELL:-}")"
  case "$shname" in
    zsh)  rc="$HOME/.zshrc" ;;
    bash) if [[ -f "$HOME/.bashrc" ]]; then rc="$HOME/.bashrc"
          elif [[ -f "$HOME/.bash_profile" ]]; then rc="$HOME/.bash_profile"
          else rc="$HOME/.profile"; fi ;;
    fish) mkdir -p "$HOME/.config/fish/conf.d"
          rc="$HOME/.config/fish/conf.d/shiel.fish"
          line='fish_add_path "$HOME/.local/bin"' ;;
    *)    rc="$HOME/.profile" ;;
  esac
  if [[ ! -f "$rc" ]] || ! grep -q '\.local/bin' "$rc" 2>/dev/null; then
    printf '\n# Shiel CLI\n%s\n' "$line" >> "$rc"
  fi
  note "Open a new Terminal to use 'shiel', or run: export PATH=\"\$HOME/.local/bin:\$PATH\""
  note "Until then, run $LOCAL_BIN/shiel"
}
# <!-- /path-setup -->
setup_shell_path

echo "ok" > "$STATUS_FILE"
release_bootstrap_lock

if [[ "$BOOTSTRAP_ONLY" == "1" ]]; then
  note "Shiel runtime ready at $APP_DIR"
  exit 0
fi

# 5. Launch the interactive web Setup Wizard
say "Opening the Shiel Setup Wizard"
WIZARD_ARGS=("--listen" "$LISTEN" "--port" "$PORT")
if [[ "$NO_OPEN" == "0" && "$LISTEN" == "127.0.0.1" ]]; then
  WIZARD_ARGS+=("--open")
fi
exec "$VENV_PY" -I "$APP_DIR/setup_server.py" "${WIZARD_ARGS[@]}"
