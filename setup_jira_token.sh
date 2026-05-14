#!/bin/bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOKEN_FILE="$DIR/jira_token.txt"

echo "Paste your Jira API token. It will not be shown while you type."
printf "Jira token: "
IFS= read -rs TOKEN
echo ""

if [ -z "$TOKEN" ]; then
  echo "No token entered. Nothing changed."
  exit 1
fi

printf "%s" "$TOKEN" > "$TOKEN_FILE"
chmod 600 "$TOKEN_FILE"

echo "Saved Jira token to:"
echo "  $TOKEN_FILE"
