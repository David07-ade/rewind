# Rewind v2: the "blow their minds" upgrade (2026-11-25)

Builds on `docs/design.md`; v1 is live and passes end to end (sort 8 docs in about 20s, Q&A correct, undo in about 5s, Pinecone cleared).

## Intent
Win the Fly.io Sprites hackathon. The pitch, in one line: **"Give an AI agent real power over your paperwork without fear, because every step it takes is a point in time you can travel back (and forward) to."**
Sprite checkpoints are the hero: the judges are the Fly team, and this shows checkpoints doing something nobody else's agent does.

## Goals (all four, user decision 2026-11-25)
1. **Time machine with redo**
   - A visual timeline of every agent step.
   - Click any point to go back to it. Go *forward* again afterwards (redo).
2. **The agent does real work**
   - Beyond sorting: draft letters from your documents, make a calendar (.ics) of deadlines with reminders, give a "what needs my attention" briefing, and carry out destructive clean-ups ("delete the old receipts").
   - Each step is a separate point on the timeline.
3. **Talk to the timeline**
   - "Go back to before you deleted the receipts", "undo the last two things", "what did you change today?"
   - The agent picks the right point itself and says which one before jumping.
   - "Put the receipts back in the inbox" works as a selective, journal-based undo of file moves.
4. **Polish for the judges**
   - A redesigned UI: live per-document progress, with cards animating into their folders.
   - A public demo link with a passcode, and a "Reset demo" button.
   - A README with an architecture diagram and a GIF.

## Non-goals and anti-goals
- No real personal data; sample documents only.
- No new connectors or external services beyond Pinecone. No user accounts.
- Anti-goal: a demo that can break live. Every feature must work twice in a row, after a rewind, and after a reset.

## Facts verified on the Sprite (2026-11-25)
- `sprite-env checkpoints list` returns every checkpoint with its comment. The list is platform state, so it survives restores.
- Every restore automatically creates a `pre-restore …` checkpoint first. **Redo means restoring that one.**
- Pinecone (index `rewind-mem`) supports these through the gateway:
  - `vectors/delete {"deleteAll":true,"namespace":"default"}`
  - `vectors/list`
  - `describe_index_stats`
  - records upsert and search
- Claude Code runs headless on the Sprite with `CLAUDE_CODE_OAUTH_TOKEN`.

## How (decided)
### Timeline
- The timeline is built from `checkpoints list`.
- Agent checkpoints get the comment prefix `rw|<kind>|<label>`, for example `rw|sort|Sorted 8 documents`. Kinds are upload, sort, draft, calendar, delete, restore-files, demo-start.
- Platform `pre-restore` checkpoints newer than the current deploy show up as "Before you went back".
- **Safety:** never offer points older than the latest `rewind: deployed` checkpoint, so a rewind can never roll back the app code.
- A jump uses the existing delayed-restore flow, and the UI waits for the new boot id.

### Pinecone stays consistent with whatever point you are at
- The disk is the source of truth. A manifest at `state/index.json` lists every record (id, text, fields) that should exist.
- On every boot, `deleteAll` the namespace, then upsert the manifest. Typically there are fewer than 50 records, which takes about 2 seconds.
- Undo no longer needs to delete records first, so the old "delete ids, then restore" ordering goes away.
- While the resync runs, the UI shows "Rebuilding memory…" and questions wait.

### Real work
Claude only ever *returns text or JSON*. Our code writes the files, so Claude still gets no write tools.
- **Draft letter:** asked in chat, for example "draft a lease non-renewal notice". Answer-style retrieval feeds Claude, which returns a markdown letter. It's saved to `filed/Drafts/<date>_<slug>.md`.
- **Calendar:** built deterministically from extracted deadlines into `filed/deadlines.ics`, with a VALARM reminder 3 days before each one. It can be downloaded from the UI.
- **Briefing:** "what needs my attention?" lists overdue and next-14-day items, computed in code with today's date, and Claude phrases them.
- **Delete:** "delete the receipts", or a named document. Claude maps the request to concrete file paths from the current list. The UI shows them and needs one **Confirm** click. Then the files are deleted for real and the matching records removed from the manifest.

### Talk to the timeline
- Rewind's own intents are matched before questions.
- For a time-travel request, Claude gets the timeline (id, kind, label, time) and returns `{"target": id, "why": …}`.
- Rewind replies "I'll take you back to *before 'Deleted 2 receipts'*", with **Go** and **Cancel** buttons. Nothing jumps without a click.
- "What did you change today?" is answered from the timeline.
- Selective undo ("put the receipts back in the inbox") reverses journal-recorded moves for files that still exist, and is its own checkpoint.

### Polish
- **Live progress:** `/status` carries per-document events (reading, filed to X), and the UI animates them.
- **Passcode gate:**
  - The env var `REWIND_PASSCODE` is required for every route except `/health`, using a signed cookie.
  - The Sprite URL is made public only after you approve.
  - Rate limit: one job at a time (exists), plus at most 30 Claude calls per hour.
- **Reset demo:**
  - Rewinds to the latest `rw|demo-start` checkpoint.
  - The demo-start state is the 8 samples in the inbox and nothing filed. It's created by `scripts/demo-start.sh`.
- **UI design:** done with the frontend-design skill, keeping one HTML file with no build step.
- **README:** a diagram (SVG), a GIF of the sort, rewind and redo flow, and the setup steps (including the classic Pinecone index command).

## Order of work (each step ships and is demoable on its own)
1. Manifest and boot resync, timeline API and UI, jump and redo.
2. Real work: draft, calendar, briefing, delete with confirm.
3. Talk to the timeline and selective undo.
4. Live progress, the UI redesign, passcode and reset.
5. README, GIF, demo video script, social posts.

Deadline: submit by midnight PST on 2026-11-29. The user's repro-fix video and posts are due 2026-11-26 IST, so work on Rewind continues alongside that.

## Left to the builder
Exact UI visuals (within frontend-design guidance), Claude prompt wording, and the internal module split.
