#!/usr/bin/env bash
# Double-click launcher for macOS Finder.
# Opens Terminal and runs Shiel's one-click installer + Setup Wizard in your browser.
# If Finder says it "could not verify" this file, right-click it and choose Open.
# Run from a folder that is easy to delete (Downloads, Desktop, a mounted disk image, a temp folder),
# it installs to ~/.local/share/shiel-app instead of in place, so cleaning up the folder you
# downloaded cannot remove the install, its models or its chat data. Set SHIEL_INSTALL_IN_PLACE=1
# to install in the folder anyway.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
INSTALLER_URL="https://raw.githubusercontent.com/shiel-app/shiel-app/main/install.sh"

is_transient_dir() {
  case "$1" in
    "$HOME/Downloads"|"$HOME/Downloads/"*|"$HOME/Desktop"|"$HOME/Desktop/"*|/Volumes/*|/tmp/*|/private/tmp/*|/var/folders/*|/private/var/folders/*) return 0 ;;
  esac
  return 1
}

if [[ -f "$HERE/install.sh" ]] && { [[ "${SHIEL_INSTALL_IN_PLACE:-}" == "1" ]] || ! is_transient_dir "$HERE"; }; then
  exec bash "$HERE/install.sh"
fi
if [[ -f "$HERE/install.sh" ]]; then
  echo "This folder ($HERE) looks temporary, so Shiel installs to ~/.local/share/shiel-app instead."
  echo "You can delete this folder after the install finishes."
fi
exec bash <(curl -fsSL "$INSTALLER_URL")
