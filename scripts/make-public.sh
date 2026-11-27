#!/usr/bin/env bash
# Make the Sprite's URL publicly reachable (no Fly login needed). Undo with: scripts/make-public.sh private
set -euo pipefail
MODE="${1:-public}"; [ "$MODE" = public ] && AUTH=public || AUTH=sprite
SPRITE="${SPRITE:-rewind-agent}"
CRED="${FLY_AGENT_CREDS:-$HOME/.fly-agent/credentials.json}"
ST=$(python -c "import json,sys; print(json.load(open(sys.argv[1]))['sprites_token'])" "$CRED")
curl -s -X PUT -H "Authorization: Bearer $ST" -H "Content-Type: application/json" \
  -d "{\"url_settings\":{\"auth\":\"$AUTH\"}}" "https://api.sprites.dev/v1/sprites/$SPRITE" \
  >/dev/null
curl -s -H "Authorization: Bearer $ST" "https://api.sprites.dev/v1/sprites/$SPRITE" | grep -o '"url_settings":{[^}]*}'
