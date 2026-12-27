#!/bin/sh
# Uninstall OVCM for the current macOS user.
# Stops only the ovcm process started from this user's OVCM home, removes the
# runtime, and KEEPS configuration, keys, ledger and artifacts unless --purge-data
# is given (and confirmed). External data directories are never deleted.
set -eu
case "$(uname -s)" in
  Darwin) RUNTIME="$HOME/Library/Application Support/ovcm-runtime"; HOMEDIR="$HOME/Library/Application Support/ovcm" ;;
  *)      RUNTIME="${XDG_DATA_HOME:-$HOME/.local/share}/ovcm-runtime"; HOMEDIR="${XDG_DATA_HOME:-$HOME/.local/share}/ovcm" ;;
esac
PURGE=0
[ "${1:-}" = "--purge-data" ] && PURGE=1

[ -x "$RUNTIME/venv/bin/ovcm" ] && "$RUNTIME/venv/bin/ovcm" stop || true
[ -x "$RUNTIME/venv/bin/ovcm" ] && "$RUNTIME/venv/bin/ovcm" autostart disable || true
[ -L "$HOME/.local/bin/ovcm" ] && rm -f "$HOME/.local/bin/ovcm"
if [ -d "$RUNTIME" ]; then rm -rf "$RUNTIME"; echo "Removed runtime: $RUNTIME"; fi

if [ "$PURGE" = 0 ]; then
  echo "Kept configuration, keys, ledger and artifacts in $HOMEDIR (re-install picks them up)."
  echo "To delete them as well: sh uninstall.sh --purge-data"
  exit 0
fi
if [ -d "$HOMEDIR" ]; then
  echo "This permanently deletes $HOMEDIR (configuration, keys, ledger, local artifacts)."
  printf "Type DELETE to confirm: "
  read -r answer
  if [ "$answer" = "DELETE" ]; then rm -rf "$HOMEDIR"; echo "Deleted $HOMEDIR"; else echo "Not deleted."; fi
fi
