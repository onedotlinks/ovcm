#!/bin/sh
# Install or upgrade OVCM for the current macOS user (no sudo needed).
#
# Creates (or reuses) an isolated virtual environment, installs the hash-pinned
# dependencies from requirements-macos.lock and the bundled ovcm wheel, then runs
# `ovcm preflight`. Safe to re-run: configuration and data are never touched.
#
# Usage: sh install.sh [--python /path/to/python3.14] [--add-to-path]
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
case "$(uname -s)" in
  Darwin) RUNTIME="$HOME/Library/Application Support/ovcm-runtime" ;;
  *)      RUNTIME="${XDG_DATA_HOME:-$HOME/.local/share}/ovcm-runtime" ;;
esac
VENV="$RUNTIME/venv"
BIN="$RUNTIME/bin"
MIN_FREE_GIB=5
PYTHON=""
ADD_TO_PATH=0

while [ $# -gt 0 ]; do
  case "$1" in
    --python) PYTHON="$2"; shift 2 ;;
    --add-to-path) ADD_TO_PATH=1; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

fail() { echo "ERROR: $*" >&2; exit 1; }

is_tested_python() {
  [ -n "$1" ] && "$1" -c 'import sys,struct; sys.exit(0 if sys.version_info[:2]==(3,14) and struct.calcsize("P")==8 else 1)' 2>/dev/null
}

if [ -z "$PYTHON" ]; then
  for c in python3.14 /Library/Frameworks/Python.framework/Versions/3.14/bin/python3 python3; do
    p=$(command -v "$c" 2>/dev/null || true)
    if is_tested_python "$p"; then PYTHON="$p"; break; fi
  done
fi
is_tested_python "$PYTHON" || fail "Python 3.14 not found. Install it from https://www.python.org/downloads/macos/ then re-run (or pass --python)."
echo "Using Python: $PYTHON"

free_kib=$(df -k / | awk 'NR==2 {print $4}')
free_gib=$((free_kib / 1024 / 1024))
[ "$free_gib" -ge "$MIN_FREE_GIB" ] || fail "/ has ${free_gib} GiB free; OVCM requires at least ${MIN_FREE_GIB} GiB. Free space manually first."

WHEEL=$(ls "$HERE"/ovcm-*.whl 2>/dev/null | sort | tail -1 || true)
LOCK="$HERE/requirements-macos.lock"
[ -n "$WHEEL" ] || fail "no ovcm-*.whl next to install.sh; run it from the unpacked release folder"
[ -f "$LOCK" ] || fail "requirements-macos.lock missing from the release folder"
if [ -f "$HERE/SHA256SUMS.txt" ]; then
  name=$(basename "$WHEEL")
  # tr: tolerate a SHA256SUMS.txt with Windows line endings (releases are built on the master PC)
  expected=$(tr -d '\r' < "$HERE/SHA256SUMS.txt" | grep " $name\$" | awk '{print $1}')
  actual=$(shasum -a 256 "$WHEEL" | awk '{print $1}')
  [ -n "$expected" ] || fail "$name is not listed in SHA256SUMS.txt"
  [ "$expected" = "$actual" ] || fail "checksum mismatch for $name"
  echo "Checksum OK: $name"
fi

mkdir -p "$RUNTIME" "$BIN"
if ! is_tested_python "$VENV/bin/python"; then
  echo "Creating virtual environment in $VENV"
  "$PYTHON" -m venv "$VENV"
else
  echo "Reusing virtual environment in $VENV"
fi
"$VENV/bin/python" -m pip install --disable-pip-version-check --no-input --quiet --require-hashes --only-binary=:all: -r "$LOCK"
"$VENV/bin/python" -m pip install --disable-pip-version-check --no-input --quiet --no-deps --force-reinstall "$WHEEL"

ln -sf "$VENV/bin/ovcm" "$BIN/ovcm"
if [ "$ADD_TO_PATH" = 1 ]; then
  mkdir -p "$HOME/.local/bin"
  ln -sf "$VENV/bin/ovcm" "$HOME/.local/bin/ovcm"
  echo "Linked $HOME/.local/bin/ovcm"
  # macOS's zsh does not have ~/.local/bin on PATH: add it once to ~/.zprofile (new Terminal windows).
  case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *)
      if ! grep -qs '.local/bin' "$HOME/.zprofile"; then
        printf '\n# added by the OVCM installer\nexport PATH="$HOME/.local/bin:$PATH"\n' >> "$HOME/.zprofile"
        echo "Added ~/.local/bin to PATH in ~/.zprofile: open a new Terminal window to use 'ovcm'."
      fi ;;
  esac
fi

"$BIN/ovcm" --version
echo
"$BIN/ovcm" preflight || true
echo
echo "Installed. Command: $BIN/ovcm"
echo "Next (worker): \"$BIN/ovcm\" init --role worker --name <name> --master https://<master-IP>:8443"
