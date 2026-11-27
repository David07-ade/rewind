# Rewind v4: a private workspace for every person (2026-11-26)

## Intent
The user asked for every visitor to work in their own private workspace: their own documents, AI memory, timeline and time travel, with no visitor seeing another's actions. Signing in should be possible but not required.

User decisions (2026-11-26): **workspace per person** and **instant + optional account**.

Also requested:
- the "Find…" chip becomes "Find";
- the sample documents can be cleared so people can work on their own documents ("Start fresh").

## Design
- **Tenancy without rewriting the app.** The existing single-workspace FastAPI app (`create_app(root, deps)`) becomes the per-workspace engine. A new outer ASGI dispatcher works like this:
  - It resolves the visitor's workspace from a signed cookie `rw_ws`, which holds a random 128-bit id plus an HMAC signed with the server secret `REWIND_SECRET`. If there is no cookie, it creates a new workspace and sets one.
  - It forwards each request to that workspace's own app instance. Instances are cached (LRU). Instances with a running job are never evicted.
  - Data lives in `REWIND_DATA/ws/<id>/` (inbox, filed, trash, journal, state).
- **Per-workspace time travel.**
  - Sprite checkpoints restore the whole machine, so they can't rewind one person without rewinding everyone.
  - Each workspace therefore gets its own snapshot store, `REWIND_DATA/snap/<id>/`, which sits outside the workspace so restores can't erase it.
  - Each snapshot is a tree (path → sha) whose content lives in a shared content-addressed store, `REWIND_DATA/cas/`, so identical files are stored once.
  - `LocalSnapshots` provides the same three operations the app already uses (`checkpoint(comment) -> id`, `list() -> [{id, create_time, comment}]` and `restore(id)`). Timeline, undo/redo, travel, branches, Global Rewind and the event log all work unchanged.
  - A restore rewrites that workspace's files, then the dispatcher recycles that workspace's app instance (a new boot id). The UI's existing overlay, reload and stopwatch flow is untouched.
  - Travel becomes about 1 s instead of about 15 s.
- **Sprite checkpoints** stay for the whole machine: every deploy, plus a backup the operator triggers. The README describes this honestly as the infrastructure layer of undo.
- **AI memory per workspace.** Pinecone namespace `ws-<id>`. Boot resync touches only that namespace.
- **Accounts (optional):**
  - `POST /account/signup {email, password}` attaches the current workspace to an account. Passwords use `hashlib.scrypt` with a per-user salt.
  - `POST /account/login` switches the cookie to that account's workspace.
  - `POST /account/logout` clears the cookie, so the next visit starts a new anonymous workspace.
  - `GET /account` returns `{email | null}`.
  - Accounts live in `REWIND_DATA/accounts.json`, outside every workspace, with atomic writes.
  - The existing login throttle (5 failures/min/IP) applies. Email format and password length (≥ 8) are validated.
- **Start fresh:** one reversible action that moves every document (inbox and filed) to the Trash, with a confirm. "Load sample documents" stays.
- **Limits** (public link): at most 400 workspaces. The oldest anonymous, untouched-for-7-days ones are removed when that is reached. The per-workspace document limit is 60 files / 100 MB. The global Claude caps stay as they are.
- **Passcode gate, body caps and login throttle** move to the outer dispatcher, so they apply once.

## Non-goals
- One Sprite per user (decided against: minutes of setup per user and API cost).
- Password reset by email, OAuth, and sharing workspaces between people.

## Risks
- Snapshot storage growth. Mitigated by deduplicated storage and the workspace and file caps.
- Evicting an instance mid-request. Busy instances are never evicted, and an instance is only recycled between requests.
