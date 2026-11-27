# Rewind v3.1: polish, personality, speed, Global Rewind (2026-11-26)

These are the user's notes from 2026-11-26 after trying v3 live.

## Goals
1. **Timeline strip looks unprofessional.** The connector line runs through the dashed "next step" pill. Fix: the connector stops at each pill, and the future slot gets a clean ghost style.
2. **One-click theme switch** in the header (sun/moon), remembered per browser. Settings keeps the same control.
3. **Speed:**
   - Sort reads up to 12 documents in parallel instead of 4. Measured on the Sprite: 8 CPUs and 8 GB free; one extraction takes about 5–6 s; a faster model gives no gain (Haiku measured 6.4 s against 5.3 s).
   - Expected sort of 11 docs: about 7–9 s, down from about 20 s.
   - Also: optimistic UI (instant feedback, skeletons) and no blocking spinners.
4. **Spice up the UI:**
   - A richer visual identity: gradient accent (violet to electric blue), soft glow on primary actions, glassy panels, tasteful motion, toasts with success animations, and an upload progress bar.
   - A **subtle "tape rewind" animation** during time travel.
   - Dark mode becomes the showcase look, matching the user's references. Light mode stays polished. The default follows the system.
5. **New logo:** an original animated mark (a rewind-arrow loop around a document/tape reel) plus a wordmark. Idle micro-animation; it spins backwards during a rewind.
6. **About Rewind docs:** a proper in-app documentation panel with these sections:
   - What Rewind is
   - How the two layers of undo work
   - What the AI can do (and what it never does)
   - Your data and safety
   - FAQ (8–10 questions)
   - Keyboard shortcuts
   - Built with (Fly.io Sprites, Claude Code, Pinecone)
7. **Dashboard layout from the user's reference:** left sidebar, main workspace, right copilot, and a **permanent bottom timeline dock**. The dock is an interactive scrubber with every action, You/AI badges, times and one-click restore. It replaces the top strip.
8. **History panel like the reference "Version History":**
   - a vertical list with time, actor and a description;
   - a **selected-checkpoint detail** ("10:04 AM, Before document reorganisation") with a before/after preview and **Restore this checkpoint**.
   - Restoring creates a new event and never destroys later history (already true).
9. **Global Rewind:** "I don't like the changes you just made. Undo everything."
   - It reverses **every AI operation since your last own action**, or "today", as **one transaction recorded as one new event**.
   - The reply reads "All 24 operations reversed. Your original documents and folder structure are back."
   - Built on the existing per-event revert, with a single checkpoint for the whole group.
10. **Undo and Redo say what they reverse:** hovering or labels show, for example, "Undo: Renamed 11 documents".
11. **Onboarding:** an empty workspace shows a welcome card with **"Load sample documents"**, a one-click 11-doc demo set already on the server. Judges then never land on an empty or messy workspace. It comes with suggested prompts.

## Non-goals
- **Receipt camera edge detection and auto-crop.** Real computer vision in the browser with no libraries is a multi-day job, and a half-working version would look worse than none. The camera button stays.
- **Shared workspaces** (as before).

## Constraints
- All v3 behaviour and safety stay.
- Same stack.
- The demo video and submission still need time before Nov 29 PST. Items are built in the order above, and items 7–8 are the biggest.
