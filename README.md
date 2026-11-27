# Rewind

**A paperwork agent you can always take back in time.**

> Give an AI agent real power over your paperwork without fear — every step it takes is a point in time you can travel back (and forward) to.

Built for the Fly.io Sprites hackathon (Nov 2026).

**Note for judges:** if the link shows a 502, the Sprite is waking from sleep. Wait about 20 s and refresh.

## What it does

Rewind is an AI document workspace. Drop in receipts, bills, contracts and letters; headless Claude Code reads them, proposes how to file them, and remembers them in Pinecone. You work in a clean three-pane UI (sidebar, workspace, copilot) with light and dark themes, keyboard shortcuts and a built-in guide (About).

**Every visitor of the public link gets a private workspace automatically** (a signed cookie, no sign-up). Your documents, your AI memory (a Pinecone namespace per workspace) and your timeline are yours alone. Optionally create an account (email + password) to reopen the same workspace on another device.

- **Get started fast.** A welcome screen with **Load sample documents** (11 fictional documents). **Summarise** works even before anything is sorted.
- **A copilot that proposes, you approve.** Ask it to sort, organise or rename, move, delete or edit, and it returns a list of proposed changes. Nothing happens until you press **Approve all** or tick items and press **Approve selected**. Changes show before/after comparison cards (folder, filename, contents).
- **Live agent activity.** A stepper shows what the agent is doing (reading, extracting, creating a folder, moving a file, checkpoint saved).
- **Search with written answers and sources** ("when does my lease end?"); each source opens the document.
- **Compare** two documents or two versions (field by field for PDFs and images, line diff for text).
- **AI editing** of text documents (drafts, notes), shown as a diff before you approve; the original stays as a version.
- **Overview** with upcoming reminders and totals per category, **duplicate detection**, **related documents**, and a **calendar** export (`.ics`).
- **Remove sample documents** (only the samples go) versus **Start fresh** (everything to Trash). Both are reversible.

## Two layers of undo

**1. Workspace time travel.** Every action takes a snapshot of that workspace: its files, stored content-addressed and deduplicated, so identical files are kept once. You can jump to any point on the timeline, undo and redo. A round trip took about 1.5 s measured live. Because a travel first saves where you are, going forward again is just another jump. Memory is rebuilt for the point you land on, so search and answers match it.

**Branches ("Try a different path from here").** Going back and doing something new starts a branch instead of throwing the old future away; nothing is lost. A branch switcher lists them, and each can be renamed.

**2. Operation history.** Every change is also recorded in an event log with an actor (**You** or **AI**) and per-file changes: before and after path plus a content hash, with contents kept in a content-addressed blob store. This enables finer-grained undo:

- **Rewind this** reverses one operation, as a new event. Only files still in the state that operation left them are reversed; newer work is never overwritten.
- **Undo everything you just did** (Global Rewind) reverses the AI's whole latest run as one new event.
- **Trash and Recover.** Deleting moves a document to Trash. Emptying it needs a confirm, and the step stays on the timeline.
- Per-document versions, with preview, compare and restore.

**The infrastructure layer.** The whole app runs on a Fly.io Sprite. Sprite checkpoints back up the entire machine on every deploy. They are not used per visitor, because a restore brings back the whole machine, which would rewind everyone at once. Per-workspace snapshots do that job instead.

![Architecture](docs/architecture.svg)

## How it works

- **Browser UI.** Static HTML, CSS and JS, no build step.
- **Tenancy dispatcher.** An outer ASGI app resolves the signed cookie to a workspace and forwards each request to that workspace's own engine (a FastAPI app over its own directory). It also applies the cross-site check, body caps and per-IP throttles once.
- **Per-workspace engine.** Upload, chat, documents, search, proposals and approval, history and revert, compare, trash, timeline, travel and branches. Shared and per-workspace caps limit Claude calls.
- **Claude Code, headless** (`claude -p`, authenticated with `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`). For extraction it may only Read a private copy of the one document; for everything else it gets no tools. It returns text or JSON, and Rewind's own code validates the plan and writes the files, so Claude never has write access.
- **Proposals, approve, apply.** The plan is validated (paths, collisions, files unchanged since planning), shown to you, and only approved items are applied, each recorded as an event.
- **Disk** is the source of truth. Each workspace holds `inbox/`, `filed/`, `trash/`, `journal/` and `state/` (position, branch, memory index, event log, blobs). Its snapshots and branch registry live outside the workspace tree, so a restore cannot erase them.
- **Pinecone memory** is a classic integrated index, `rewind-mem` (`llama-text-embed-v2`, text field `text`), one namespace per workspace, reached through the Sprites Pinecone connector gateway, so no API key lives on the Sprite. On boot a workspace rebuilds only its own namespace.
- **Accounts** (optional) are stored outside every workspace; passwords use scrypt with a per-user salt.
- **Talk to the timeline.** Ask "Go back to before you deleted the receipts"; Claude picks a point, Rewind says which, and nothing jumps until you click **Go**.

## Measured live on the real Sprite

- 11 documents read and a filing plan produced in about 11-12 s (12 documents are read in parallel).
- A summary before sorting took about 18 s; the sort afterwards about 2 s, because it reuses what was already read.
- Time travel: about 1.5 s.
- Two visitors were verified to be fully isolated from each other; cross-site POSTs are blocked.
- **Prompt-injection test:** a document telling the AI to read a secret file was refused and nothing leaked, because extraction reads only a private copy of that one document.

## Safety

- Claude has no write, shell or web tools. Extraction reads only a private copy of one document.
- Nothing destructive happens without approval or a confirm, and deletes go to Trash.
- Per-IP throttles, scrypt-hashed passwords, signed cookies and a CSRF guard.
- Files are served inline only for an allow-list of types (PDF and common images); everything else is an attachment.
- Shared and per-workspace caps on Claude calls, plus limits on upload count and size.
- Cleanup when the server is full: anonymous workspaces idle for 7 days go first, accounts after 30 days idle.
- Optional `REWIND_PASSCODE` protects every route except `/health`.

## Next

- Shared workspaces between people.
- Password reset by email.

## Setup

1. **Sprite.** Create a Sprite (e.g. `rewind-agent`) and note your Sprites API token. The deploy scripts read it from `~/.fly-agent/credentials.json` (`{"sprites_token": "..."}`); keep that file out of git.
2. **Pinecone.** Add the Pinecone connector to the Sprite (access policy: names starting with `rewind`). Create a *classic* integrated index named `rewind-mem` with the Pinecone API (the console now makes document-schema indexes, which the Sprites connector cannot use yet), using your own key:
   `curl -X POST https://api.pinecone.io/indexes/create-for-model -H "Api-Key: $PINECONE_API_KEY" -H "X-Pinecone-API-Version: 2025-04" -H 'Content-Type: application/json' -d '{"name":"rewind-mem","cloud":"aws","region":"us-east-1","embed":{"model":"llama-text-embed-v2","field_map":{"text":"text"}}}'`

   Then tell Rewind where the index is. `REWIND_PINECONE_URL` is required (it names your own connector, so it is not in the code); without it the app still starts but memory shows an error. Put it in an untracked local config, `~/.fly-agent/rewind.conf`, which `scripts/deploy.sh` reads and writes into the Sprite's launcher:
   ```
   REWIND_PINECONE_URL='https://api.sprites.dev/v1/gateway/pinecone/<connector-id>/indexes/rewind-mem'
   ```
   with `<connector-id>` replaced by your Pinecone connector's id. The deploy stops with a clear message if it is missing.
3. **Claude Code.** On your own machine run `claude setup-token` and save the token to `~/.fly-agent/claude-token.txt`.
4. **Deploy.**
   ```
   pip install -r requirements-dev.txt     # only needed for the sample generator
   scripts/deploy.sh                        # uploads code, builds the venv, (re)creates the service, takes a Sprite checkpoint
   scripts/set-claude-token.sh              # installs the Claude token (mode 600), restarts, checkpoints
   ```
   Both scripts are idempotent. The deploy prints the Sprite URL. `REWIND_SECRET` (the cookie-signing key) is generated automatically on the Sprite if you don't set it.
5. **Make it public.** `scripts/make-public.sh` exposes the Sprite URL (run it with `private` to undo). Each visitor then gets a private workspace. For a locked-down instance, set `REWIND_PASSCODE` so every route except `/health` needs it.
6. **Sample documents.** `python samples/make_samples.py` writes 11 fictional documents (PDF and PNG) to `samples/out/`. `scripts/upload-samples.sh` uploads them to the Sprite for the **Load sample documents** button. It does not stop the service or touch any workspace (`scripts/demo-start.sh` is the old name for the same script). Set `CHECKPOINT=1` to also take a Sprite checkpoint.

## Try it locally

A preview of the whole UI with no Sprite, no Claude and no Pinecone (extraction, answers and snapshots are faked in memory):

```
.venv/Scripts/python scripts/dev_server.py     # Windows
python scripts/dev_server.py                   # macOS / Linux
```

Then open http://127.0.0.1:8765.

## Tests

```
python -m venv .venv
# Windows
.venv/Scripts/pip install -r requirements.txt
.venv/Scripts/python -m pytest
# Linux / macOS
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest
```

## License

MIT, see [LICENSE](LICENSE).
