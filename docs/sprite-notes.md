# Sprite spike notes (Task 1)

Sprite `rewind-agent`, URL <your-sprite-url>, org: <your-org>.
Sprite env 0.0.5, Ubuntu, user `sprite` (sudo), Python 3.13.17, uv 0.13.7, Node 24, 8 vCPU, 8 GB RAM, 99 GB disk.
Credentials: `~/.fly-agent/credentials.json` (`sprites_token`, never commit).

## Running commands / uploading files from the laptop
- `scripts/sx.sh "<shell cmd>"` runs a command on the Sprite and prints clean output
  (POST `https://api.sprites.dev/v1/sprites/rewind-agent/exec?cmd=sh&cmd=-c&cmd=<urlencoded>`, Bearer token, output piped through `tr -cd '[:print:]\n\t'`).
- The `sprite` CLI is NOT installed locally (Windows); the REST API below does everything we need.
- Upload one file (verified):
  `curl -X PUT -H "Authorization: Bearer $ST" -H "Content-Type: application/octet-stream" --data-binary @local.file "https://api.sprites.dev/v1/sprites/rewind-agent/fs/write?path=/home/sprite/x/y.txt&workingDir=/&mkdir=true"`
  returns `{"path":...,"size":13,"mode":"644"}`. Also verified: `GET .../fs/read?path=...&workingDir=/` (raw bytes), `GET .../fs/list?path=...&workingDir=/`.
- Deploy plan for Task 7: `tar czf app.tgz ...`, PUT it to `/home/sprite/app.tgz` via fs/write, then `sx.sh "mkdir -p ~/app && tar xzf ~/app.tgz -C ~/app"`.
- Other REST endpoints (base `https://api.sprites.dev/v1/sprites/rewind-agent`): `GET /services`, `GET /checkpoints`, `PUT` on the base path (URL settings).

## Step 1: Pinecone via the connector gateway
Base: `G=https://api.sprites.dev/v1/gateway/pinecone/<connector-id>` (callable only from inside the Sprite, no auth header).
- **Index CANNOT be created through the gateway.** `POST $G/indexes/create-for-model` and `POST $G/indexes`
  both return HTTP 403 `{"error":"endpoint is not supported by the Pinecone connector"}`. The gateway is an allowlist.
  Also 403 (unsupported): `GET /collections`, `/backups`, `/assistant/assistants`, `DELETE|PATCH /indexes/{name}`,
  `GET /indexes/{name}/describe_index_stats`, `GET /indexes/{name}/records/namespaces`.
  => The user must create index `rewind-docs` in the Pinecone console (integrated embedding, llama-text-embed-v2, field map text->text,
  aws us-east-1) on the account the connector is bound to. Then re-run the data-plane checks below. (Upsert/search/delete paths NOT yet verified.)
- Works (verified from inside the Sprite):
  - `GET $G/indexes` -> `{"indexes":[]}`; `GET $G/indexes/rewind-docs` -> 404 `{"error":{"code":"NOT_FOUND",...}}` (index absent).
  - `GET $G/models` -> inference models (llama-text-embed-v2 dense 1024, multilingual-e5-large, pinecone-sparse-english-v0, rerankers bge-reranker-v2-m3, cohere-rerank-4-fast, pinecone-rerank-v0).
  - `POST $G/embed` body `{"model":"llama-text-embed-v2","parameters":{"input_type":"passage","truncate":"END"},"inputs":[{"text":"..."}]}`
    -> `{"model":..,"vector_type":"dense","data":[{"vector_type":"dense","values":[...1024 floats]}]}`. `input_type` (`passage` or `query`) is required.
  - `POST $G/rerank` is routed (422 on empty body: needs `model`).
- Data-plane paths are routed to the upstream (a nonexistent index gives 404 `{"error":"could not resolve the upstream resource"}`, not the 403 allowlist error), for:
  `POST $G/indexes/rewind-docs/records/namespaces/default/search`, `POST .../vectors/upsert`, `POST .../query`, `POST .../describe_index_stats`.
  Unverified until the index exists. Try first: `POST $G/indexes/rewind-docs/records/namespaces/default/upsert` (NDJSON body), `.../search` body
  `{"query":{"inputs":{"text":"..."},"top_k":3},"fields":["text"]}`, delete `POST .../vectors/delete` `{"ids":[...]}`.
- **Fallback if the index can't be created:** use `POST $G/embed` for vectors and keep them in SQLite/numpy on the Sprite (cosine search in-process). 1024 dims x a few hundred docs is trivial.

## Step 2: Checkpoints (verified)
- `sprite-env checkpoints create --comment test` prints NDJSON lines; last: `{"type":"complete","data":"Checkpoint v2 created successfully",...}`; the id is in the line `  ID: v2`. Takes ~0.1 s.
- `sprite-env checkpoints list` -> JSON array `[{"id":"Current",..},{"id":"v2","comment":"test",..},{"id":"v1","comment":"initial checkpoint"}]`. `get <id>` also exists. No delete subcommand.
- `sprite-env checkpoints restore v3` returns immediately: `{"checkpoint_id":"v3","message":"Restore initiated. Environment will restart shortly.","status":"accepted"}`.
  Restore is async; the environment restarts and exec sessions end. Exec answered again within ~2 s and the service was running 2.4 s after the call.
  A file written after the checkpoint (`~/after.txt`) was gone; files from before remained. Restore auto-creates a "pre-restore" checkpoint (v4), so ids keep increasing.
- REST equivalents: `GET/POST /v1/sprites/rewind-agent/checkpoints`, `POST .../checkpoints/{id}/restore` (NDJSON).

## Step 3: Service across restore, URL, auth (verified)
- Create a service (verified with python http.server):
  `sprite-env services create <name> --cmd python3 --args -m,uvicorn,app:app,--host,0.0.0.0,--port,8080 --dir /home/sprite/app --env K=V --http-port 8080`
  (`--args` comma separated, no spaces; `--needs` for deps). Others: `services list|get|start|stop|restart|delete`; logs at `/.sprite/logs/services/<name>.log`.
- Service definitions live in the checkpoint: after restoring v3 (taken with the service present) the service was running again automatically (new pid) and `curl localhost:8080/` worked.
  Services also auto-start at Sprite boot and auto-restart on crash (backoff 1-60 s). A service created AFTER a checkpoint vanishes if you restore the older one.
- URL -> port: the proxy routes to 8080 by default, or to the `--http-port` of the one service that sets it.
- URL auth now: `GET /v1/sprites/rewind-agent` shows `"url_settings":{"auth":"sprite","private_access":"admins"}`.
  Unauthenticated `curl <your-sprite-url>` -> 302 to sprites.dev/auth/sprite. With `Authorization: Bearer $ST` -> 200 and the app body (verified, also after restore).
- **Public access for judges (NOT applied):**
  `curl -X PUT -H "Authorization: Bearer $ST" -H "Content-Type: application/json" -d '{"url_settings":{"auth":"public"}}' https://api.sprites.dev/v1/sprites/rewind-agent`
  (or `sprite url update --auth public`). Revert with `{"auth":"sprite"}` (`--auth default`). Enum: `sprite|public`. The app must then handle its own auth and expose no secrets/debug endpoints.

## Step 4: Claude Code on the Sprite
- Installed: `/home/sprite/.local/bin/claude`, version 2.1.319.
- NOT logged in: `claude -p "say ok" --output-format json` outputs JSON `{"is_error":true,"result":"Not logged in  Please run /login","terminal_reason":"api_error"}`; `claude auth status` -> `loggedIn:false`.
  Not tested: reading a PDF/image by path (needs login).
- What the user must do (one of):
  1. (Preferred; non-interactive afterwards) On their own machine, in a terminal where Claude Code is signed in with their subscription, run `claude setup-token` and copy the long-lived token. Put it on the Sprite as env `CLAUDE_CODE_OAUTH_TOKEN` (service `--env`, or a private env file). Never commit it.
  2. Interactive: open a Sprite shell (`sprite console -s rewind-agent`; needs the sprite CLI installed locally), run `claude`, then `/login`.
  After that verify: `scripts/sx.sh "cd /tmp && claude -p 'say ok' --output-format json"`, then a PDF-by-path test.
