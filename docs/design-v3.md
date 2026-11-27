# Rewind v3: AI document workspace with time travel (2026-11-26)

Builds on v2 (`docs/design-v2.md`), which is live and fully tested (323 tests, live run passed).
The source is the user's observations from 2026-11-26: a premium workspace, the timeline as the signature feature, a copilot that proposes before it acts, and "Time Travel for Everything".

## Intent
Turn Rewind from a chat page into a polished **AI document workspace** where every change, by you or by the AI, is visible, explainable and reversible.
The pitch stays the same: give an AI real power over your documents without fear.

## Key design decision: two layers of undo
1. **Workspace time travel (exists).** Every action is a Sprite checkpoint, and a restore rewinds the whole machine: files, memory and folders.
2. **Operation history (new).** Every operation also writes an event to an on-disk event log, `state/events.jsonl`. Each event records:
   - an id, a time and an actor (**You** or **AI**);
   - a kind: upload, extract, organise, rename, move, edit, delete, recover, restore or checkpoint;
   - a list of per-file changes, each with a before state, an after state and a content hash.
   File contents are kept in a content-addressed store, `state/blobs/<sha>`.

   This makes these possible:
   - a **version history per document**, with a preview of every version;
   - **compare** any two versions;
   - **"Rewind everything you just did"**, which reverses one AI operation (for example 20 renames and moves) **as a new event**, without rolling back anything else;
   - a **Trash** with recover.

   The Sprite checkpoint list also gives a durable **audit trail** that survives restores. A restore shows up as a new "Restored to …" event and nothing is erased. Abandoned branches stay visible in the Activity view.

## Goals, phased (each phase ships, is tested and is demoable on its own)
**Phase 1: the workspace and the signature timeline**
- A new 3-pane layout in a **clean minimal light theme** with an electric-blue/violet accent, plus dark mode.
  - Left sidebar: Overview, My Documents, Receipts, Rewind History, Trash, and Settings at the bottom.
  - Centre: the document workspace (grid or list, then a document preview).
  - Right: the Rewind AI copilot and document insights.
- **Document preview:** the PDF or image inline, plus its extracted fields (party, date, amount, due date, category, summary).
- **Clickable sources** in AI answers open the document.
- **The timeline as the hero.** Events show actor badges (You / AI), times and descriptions. Clicking one previews that state (what changed). "Restore" creates a new event, and future history is never erased. **Named checkpoints:** "Save a checkpoint called Before AI editing".
- **Trash:** delete moves a document to Trash, and Recover puts it back. "Empty trash" is the only permanent delete, and it needs a confirm.
- Skeleton loading, empty states with instructions, hover feedback, a consistent icon set, and mobile layout.

**Phase 2: a copilot that proposes before it acts, plus reversible operations**
- **Proposed changes.** For organise, rename, move, delete and edit, the AI returns a plan. The UI shows it as a list ("Rename X to Y", "Move to Expenses/") with **Approve all**, per-item checkboxes and Cancel. Nothing changes until you approve.
- **Rename and move** become first-class reversible actions.
- **"Rewind everything you just did"** reverses the last AI operation through the event log, recorded as a new event.
- **AI document editing** for text documents (drafts and notes): rewrite, correct or summarise. The original is preserved as a version.
- **Version history and compare:**
  - a text diff with added and removed lines highlighted;
  - for PDFs and images, an AI-written list of differences between two documents or versions;
  - "Compare these two contracts" from chat or from a multi-select.
- **Suggested actions** in the copilot: Summarise, Extract data, Organise, Compare, Find.

**Phase 3: intelligence**
- **Search panel:** natural-language search over contents and extracted fields, with filters (category, amount range, date range). Results are document cards with the matching snippet.
- **Reminders and insights:** an Overview with upcoming deadlines ("Your phone contract renews in 14 days"), totals per category, and recent activity.
- **Duplicate detection:** identical files by hash; near-duplicates by Pinecone similarity plus matching party, amount and date. A review screen comes before anything is deleted (to Trash).
- **Document relationships:** auto-grouping of related documents, for example the same party with a matching amount (invoice, receipt and contract), shown as a group in the preview.

## Non-goals (explicit)
- **Shared workspaces and permissions.** These need real user accounts and authentication. Building that in 3 days would be shallow and risky, and the public demo has no logins. It won't be shown as a nav item. The README lists it under "Next".
- No new external services. Claude still never writes files itself and never gets write tools. Extraction stays limited to a private copy of the one document.

## Constraints
- Must keep working on the live Sprite. All v2 behaviour stays: checkpoints, timeline, Pinecone resync, limits, and the no-leak extraction.
- Deadline: midnight PST on Nov 29. The demo video and submission are needed before that, so Phase 3 items can be dropped from the bottom up if time runs short.
- Same stack: FastAPI and one static frontend with no build step. (Splitting it into a few JS and CSS files is allowed.)

## Left to the builder
Exact visuals within the clean minimal direction, the event schema details and the prompt wording.
