#!/bin/sh
# AIBF one-line installer for Linux, macOS and WSL. Detects the AI agents on this machine and wires AIBF into them.
#   curl -fsSL https://raw.githubusercontent.com/GameOwerMedia/ai-influencer-bullshit-firewall/main/install.sh | sh
#   curl -fsSL .../install.sh | sh -s -- --agents claude,cursor --project .
# Options are passed to skills/ai-influencer-bullshit-firewall/scripts/aibf_install.py (--help lists them; --dry-run changes nothing).
set -eu
GIT_TERMINAL_PROMPT=0; export GIT_TERMINAL_PROMPT

REPO_URL="${AIBF_REPO_URL:-https://github.com/GameOwerMedia/ai-influencer-bullshit-firewall}"
INSTALLER="skills/ai-influencer-bullshit-firewall/scripts/aibf_install.py"

find_python() {
  for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
      echo "$c"; return 0
    fi
  done
  return 1
}

PY="$(find_python)" || { echo "AIBF needs Python 3.11 or newer (python3 not found or too old)." >&2; exit 1; }

# 1) running from a clone: use it
SELF_DIR=""
if [ -f "$0" ]; then
  SELF_DIR="$(cd "$(dirname "$0")" 2>/dev/null && pwd)" || SELF_DIR=""
fi
if [ -n "$SELF_DIR" ] && [ -f "$SELF_DIR/$INSTALLER" ]; then
  SRC="$SELF_DIR"
else
  # 2) piped from the web: fetch the repository into ~/.aibf/src
  AIBF_ROOT="${AIBF_HOME:-$HOME/.aibf}"
  SRC="$AIBF_ROOT/src"
  mkdir -p "$AIBF_ROOT"
  if command -v git >/dev/null 2>&1; then
    if [ -d "$SRC/.git" ]; then
      git -C "$SRC" pull --ff-only --quiet
    else
      rm -rf "$SRC"; git clone --depth 1 --quiet "$REPO_URL" "$SRC"
    fi
  elif command -v curl >/dev/null 2>&1 && command -v tar >/dev/null 2>&1; then
    rm -rf "$SRC"; mkdir -p "$SRC"
    curl -fsSL "$REPO_URL/archive/refs/heads/main.tar.gz" | tar -xz --strip-components=1 -C "$SRC"
  else
    echo "Need git, or curl and tar, to fetch AIBF." >&2; exit 1
  fi
fi

exec "$PY" "$SRC/$INSTALLER" "$@"
