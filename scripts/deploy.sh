#!/usr/bin/env bash
# Idempotent deploy of Rewind to the Sprite. Run from the repo root (Git Bash / Linux / macOS).
# Env: SPRITE=rewind-agent  FLY_AGENT_CREDS=~/.fly-agent/credentials.json
#      REWIND_PINECONE_URL=https://api.sprites.dev/v1/gateway/pinecone/<connector-id>/indexes/rewind-mem
# Any of these can live in an untracked local config, $HOME/.fly-agent/rewind.conf
# (sh syntax, e.g. REWIND_PINECONE_URL=https://...), which is read first if present.
set -euo pipefail
cd "$(dirname "$0")/.."

CONF="${REWIND_CONF:-$HOME/.fly-agent/rewind.conf}"
if [ -f "$CONF" ]; then
  # shellcheck disable=SC1090
  . "$CONF"
fi
# A conf edited on Windows ends each line in CRLF; drop the stray trailing \r from the URL.
REWIND_PINECONE_URL="${REWIND_PINECONE_URL:-}"
REWIND_PINECONE_URL="${REWIND_PINECONE_URL%$'\r'}"
if [ -z "${REWIND_PINECONE_URL:-}" ]; then
  echo "REWIND_PINECONE_URL is not set. Add a line" >&2
  echo "  REWIND_PINECONE_URL=https://api.sprites.dev/v1/gateway/pinecone/<connector-id>/indexes/rewind-mem" >&2
  echo "(with your own connector id) to $CONF or the environment; see README, Setup step 2." >&2
  exit 1
fi
case "$REWIND_PINECONE_URL" in
  https://*) ;;
  *) echo "REWIND_PINECONE_URL must be an https:// URL" >&2; exit 1 ;;
esac
case "$REWIND_PINECONE_URL" in
  *"'"*|*"<"*|*">"*|*" "*)
    echo "REWIND_PINECONE_URL looks wrong (a quote, a space or a <placeholder> left in it)" >&2
    exit 1 ;;
esac

SPRITE="${SPRITE:-rewind-agent}"
CRED="${FLY_AGENT_CREDS:-$HOME/.fly-agent/credentials.json}"
ST=$(python -c "import json,sys; print(json.load(open(sys.argv[1]))['sprites_token'])" "$CRED")
API="https://api.sprites.dev/v1/sprites/$SPRITE"
SX="scripts/sx.sh"

upload() { # local remote
  curl -sf -X PUT -H "Authorization: Bearer $ST" -H "Content-Type: application/octet-stream" \
    --data-binary @"$1" "$API/fs/write?path=$2&workingDir=/&mkdir=true" >/dev/null \
    || { echo "upload failed: $1" >&2; exit 1; }
}

echo "== uploading code"
count=0
while IFS= read -r f; do
  upload "$f" "/home/sprite/app/$f"; count=$((count+1))
done < <(find rewind -type f ! -name '*.pyc' ! -path '*__pycache__*' | sort; echo requirements.txt)
echo "uploaded $count files"

# Launcher script: loads optional env file, sets HOME/PATH so `claude` and its
# login are found, sets the Pinecone index URL, then execs uvicorn (app factory) from the venv.
LAUNCH=$(mktemp)
cat > "$LAUNCH" <<'EOS'
#!/bin/sh
export HOME=/home/sprite
export PATH=/home/sprite/.local/bin:$PATH
set -a
[ -f "$HOME/.rewind.env" ] && . "$HOME/.rewind.env"
set +a
export REWIND_DATA=/home/sprite/rewind-data
EOS
printf "export REWIND_PINECONE_URL='%s'\n" "$REWIND_PINECONE_URL" >> "$LAUNCH"
cat >> "$LAUNCH" <<'EOS'
cd /home/sprite/app
exec /home/sprite/app/.venv/bin/uvicorn --factory rewind.app:create_real_app --host 0.0.0.0 --port 8080
EOS
upload "$LAUNCH" /home/sprite/app/run.sh
rm -f "$LAUNCH"

echo "== venv + requirements"
$SX "cd /home/sprite/app && chmod +x run.sh && { [ -x .venv/bin/python ] || python3 -m venv .venv; } && .venv/bin/pip install -q -r requirements.txt && echo pip-ok"

echo "== service"
$SX "sprite-env services delete rewind >/dev/null 2>&1; sprite-env services create rewind --cmd sh --args /home/sprite/app/run.sh --dir /home/sprite/app --http-port 8080; sleep 3; sprite-env services list"

echo "== health"
$SX "curl -s localhost:8080/health"

echo "== checkpoint"
$SX "sprite-env checkpoints create --comment 'rewind: deployed' | tail -2"

URL=$(curl -s -H "Authorization: Bearer $ST" "$API" \
  | python -c "import json,sys
try: print(json.load(sys.stdin).get('url') or '')
except Exception: print('')" || true)
if [ -n "$URL" ]; then echo "Sprite URL: $URL"; fi
