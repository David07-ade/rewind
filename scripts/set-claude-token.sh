#!/usr/bin/env bash
# Put a Claude Code long-lived token (from `claude setup-token`) on the Sprite, without echoing it.
# Only the CLAUDE_CODE_OAUTH_TOKEN line of ~/.rewind.env is replaced; other lines are kept.
# Usage: scripts/set-claude-token.sh [token-file]   (default ~/.fly-agent/claude-token.txt)
set -euo pipefail
cd "$(dirname "$0")/.."

TOKEN_FILE="${1:-$HOME/.fly-agent/claude-token.txt}"
[ -s "$TOKEN_FILE" ] || { echo "token file not found or empty: $TOKEN_FILE" >&2; exit 1; }
SPRITE="${SPRITE:-rewind-agent}"
CRED="${FLY_AGENT_CREDS:-$HOME/.fly-agent/credentials.json}"
ST=$(python -c "import json,sys; print(json.load(open(sys.argv[1]))['sprites_token'])" "$CRED")
API="https://api.sprites.dev/v1/sprites/$SPRITE"
SX="scripts/sx.sh"
ENVF=/home/sprite/.rewind.env
DROP=/home/sprite/.rewind-drop   # private (700) staging dir on the Sprite
NEWLINE_FILE="$DROP/token.line"

ENVTMP=$(mktemp)
trap 'rm -f "$ENVTMP"' EXIT
printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$(tr -d '\r\n ' < "$TOKEN_FILE")" > "$ENVTMP"

# Stage the new line in a private dir, then merge on the Sprite: keep every other line of
# ~/.rewind.env, replace only the token line, and write the result with mode 600.
$SX "umask 077 && mkdir -p $DROP && chmod 700 $DROP && echo staged-dir-ok"
curl -sf -X PUT -H "Authorization: Bearer $ST" -H "Content-Type: application/octet-stream" \
  --data-binary @"$ENVTMP" "$API/fs/write?path=$NEWLINE_FILE&workingDir=/&mkdir=true" >/dev/null \
  || { echo "upload failed" >&2; $SX "rm -f $NEWLINE_FILE"; exit 1; }

$SX "umask 077 && { if [ -f $ENVF ]; then grep -v -E '^[[:space:]]*(export[[:space:]]+)?CLAUDE_CODE_OAUTH_TOKEN=' $ENVF || true; fi; cat $NEWLINE_FILE; } > $ENVF.tmp && chmod 600 $ENVF.tmp && mv $ENVF.tmp $ENVF; rm -f $NEWLINE_FILE; echo merged-lines=\$(wc -l < $ENVF)"

$SX "sprite-env services restart rewind; sleep 3; sprite-env services list | head -c 300"
$SX "sprite-env checkpoints create --comment 'rewind: claude token set' | tail -2"
echo "Claude token installed (mode 600, other settings kept) and service restarted."
