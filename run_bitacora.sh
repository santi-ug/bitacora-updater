#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# run_bitacora.sh
# Fetch Jira worklogs for a week and write them into your Google Sheet.
#
# First-time setup (run once in Terminal):
#   pip3 install requests google-auth google-api-python-client
# ─────────────────────────────────────────────────────────────────────────────

set -o pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$DIR/jira_bitacora.py"
LOG="$DIR/bitacora.log"
DEFAULT_PYTHON="/Users/santi/.pyenv/versions/3.11.9/bin/python"
PYTHON="${PYTHON:-$DEFAULT_PYTHON}"

if [ ! -x "$PYTHON" ]; then
  PYTHON="python3"
fi

echo "────────────────────────────────────────"
echo " Bitácora Updater — $(date '+%Y-%m-%d %H:%M')"
echo "────────────────────────────────────────"

if [ ! -f "$SCRIPT" ]; then
  echo "❌  jira_bitacora.py not found."
  exit 1
fi

if ! "$PYTHON" "$SCRIPT" "$@" 2>&1 | tee -a "$LOG"; then
  echo ""
  echo "❌  Failed. See bitacora.log for details."
  exit 1
fi

echo ""
echo "✅  Done. Log saved to bitacora.log"
