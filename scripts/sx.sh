#!/usr/bin/env bash
# Run a shell command on the Sprite and print clean output.
# Usage: scripts/sx.sh "<shell command>"   (env: SPRITE=rewind-agent, SX_TIMEOUT=120)
set -u
CRED="${FLY_AGENT_CREDS:-$HOME/.fly-agent/credentials.json}"
ST=$(python -c "import json,sys; print(json.load(open(sys.argv[1]))['sprites_token'])" "$CRED")
SPRITE="${SPRITE:-rewind-agent}"
Q=$(python -c "import sys,urllib.parse as u; print(u.quote(sys.argv[1],safe=''))" "$1")
curl -s -m "${SX_TIMEOUT:-120}" -X POST -H "Authorization: Bearer $ST" \
  "https://api.sprites.dev/v1/sprites/$SPRITE/exec?cmd=sh&cmd=-c&cmd=$Q" | tr -cd '[:print:]\n\t'
echo
