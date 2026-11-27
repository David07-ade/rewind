#!/usr/bin/env bash
# Upload the sample documents (samples/out/*) to /home/sprite/samples/ on the Sprite.
# The app's "Load sample documents" button copies them into a workspace from there.
# This does NOT stop the service and does NOT touch REWIND_DATA (no visitor's workspace changes).
# Run from the repo root (Git Bash / Linux / macOS). Generate the files first with:
#   python samples/make_samples.py
# Env: SPRITE=rewind-agent  FLY_AGENT_CREDS=~/.fly-agent/credentials.json  CHECKPOINT=1 (optional)
set -euo pipefail
cd "$(dirname "$0")/.."

SPRITE="${SPRITE:-rewind-agent}"
CRED="${FLY_AGENT_CREDS:-$HOME/.fly-agent/credentials.json}"
PY=""; for c in python3 python; do if command -v "$c" >/dev/null && "$c" -c "" 2>/dev/null; then PY=$c; break; fi; done; [ -n "$PY" ] || { echo "python not found" >&2; exit 1; }
ST=$("$PY" -c "import json,sys; print(json.load(open(sys.argv[1]))['sprites_token'])" "$CRED")
API="https://api.sprites.dev/v1/sprites/$SPRITE"
SX="scripts/sx.sh"

upload() { # local remote
  local q
  q=$(MSYS_NO_PATHCONV=1 "$PY" -c "import sys,urllib.parse as u; print(u.quote(sys.argv[1],safe=''))" "$2")
  curl -sf -X PUT -H "Authorization: Bearer $ST" -H "Content-Type: application/octet-stream" \
    --data-binary @"$1" "$API/fs/write?path=$q&workingDir=/&mkdir=true" >/dev/null \
    || { echo "upload failed: $1" >&2; exit 1; }
}

echo "== uploading samples"
# Empty the folder rather than recreating it.
$SX "mkdir -p /home/sprite/samples; find /home/sprite/samples -mindepth 1 -delete" >/dev/null
count=0
for f in samples/out/*; do
  [ -f "$f" ] || continue
  upload "$f" "/home/sprite/samples/$(basename "$f")"; count=$((count+1))
done
[ "$count" -gt 0 ] || { echo "no files in samples/out" >&2; exit 1; }
echo "uploaded $count samples"

if [ "${CHECKPOINT:-0}" = "1" ]; then
  echo "== checkpoint"
  $SX "sprite-env checkpoints create --comment 'rewind: samples refreshed' | tail -2"
fi

echo "samples refreshed"
