# Rewind: design (Fly.io Sprites hackathon, Nov 23–29 2026)

## Intent
A personal AI agent that sorts your paperwork on a Sprite, and can undo anything it did.
Combines idea #1 (rewind/undo agent) with idea #3 (paperwork agent). Approved 2026-11-25.

## Goals
- Upload receipts, contracts and letters through a chat web page served by the Sprite.
- Agent reads each document, renames and files it into folders, extracts dates and amounts, and builds a deadline list.
- Before every job: Sprite checkpoint plus an operation log. After the job, show what changed.
- "Undo" restores the checkpoint and deletes any Pinecone records the job added.
- Ask questions about your documents ("when does my lease end?") and get answers that cite the source document, using Pinecone.

## Non-goals and anti-goals
- No Box, since the user can't get an account.
- Demo uses made-up sample documents only, with no real personal data.

## Constraints
- Must run on a Sprite and use at least one Sprites connector. Pinecone is configured in the Fly dashboard and limited to Sprites named `rewind*`.
- Must be built during the hackathon week. Submit by midnight PST on Nov 29 (about 1:30pm IST on Nov 30) with a code link, demo and description, and post on social tagging @flydotio.
- Checkpoints restore the disk only, not running processes. Agent must restart its web server after a restore. Restore ends active sessions.

## Approaches considered
- Box as file store plus connector. Dropped because the user has no Box account.
- Files on the Sprite plus Pinecone memory (chosen). Undo is reliable because the snapshot covers the files, and Pinecone adds Q&A.
- Files on the Sprite plus Ollama Cloud. Simpler, but no memory and a weaker demo.

## Decided how
- AI: Claude Code (preinstalled on the Sprite), run headless with the user's Claude subscription.
- Connector: Pinecone via the Sprites gateway (`https://api.sprites.dev/v1/gateway/...`), so no API key is stored on the Sprite.
- UI: a small web chat page on the Sprite's URL.

## Left to the builder
- Web stack, folder scheme, Pinecone index layout, embedding approach (Pinecone hosted inference preferred).
