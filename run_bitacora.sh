#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# run_bitacora.sh
# Fetch Jira worklogs for a week and write them into your Google Sheet.
#
# First-time setup (run once in Terminal):
#   pip3 install requests google-auth google-api-python-client
# ─────────────────────────────────────────────────────────────────────────────

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$DIR/jira_bitacora.py"
LOG="$DIR/bitacora.log"

echo "────────────────────────────────────────"
echo " Bitácora Updater — $(date '+%Y-%m-%d %H:%M')"
echo "────────────────────────────────────────"

if [ ! -f "$SCRIPT" ]; then
  echo "❌  jira_bitacora.py not found."
  exit 1
fi

python3 "$SCRIPT" "$@" 2>&1 | tee -a "$LOG"

echo ""
echo "✅  Done. Log saved to bitacora.log"
