"""Every agent action is a Sprite checkpoint; travel moves between them.

An action at position P checkpoints the disk *before* it runs (`begin`), then
bumps pos.json to P+1 once it succeeds (`commit`). Travel first takes a `mark`
of where we are now, so the state we leave stays reachable for redo.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from rewind import branches
from rewind.activity import of as feed_of
from rewind.limits import BUDGET_EXEMPT_KINDS, ClaudeLimit, budget_exempt
from rewind.state import read_pos, write_pos
from rewind.timeline import Timeline, build_timeline, format_comment

NOTHING_MSG = "Nothing to undo yet."
NOTHING_REDO = "Nothing to redo."
ALREADY_THERE = "We're already there."
NOT_ON_TIMELINE = "That point isn't on the timeline."
NO_POINT = "I couldn't tell which point you mean — pick one on the timeline."
NO_HISTORY = "I haven't changed anything yet."
TIMELINE_ERROR = "I couldn't read my timeline just now — try again in a moment."
STALE_POINT = "That point has changed — ask me again."


def count(n: int, noun: str) -> str:
    """"1 document", "2 documents"."""
    return f"{n} {noun}" + ("" if n == 1 else "s")


def begin(root: Path, deps, kind: str, label: str) -> str:
    gate = getattr(deps, "action_gate", None)
    if gate is not None and kind not in ("mark", "revert"):  # travelling/undoing must always stay possible
        tok = budget_exempt.set(kind in BUDGET_EXEMPT_KINDS)
        try:
            gate()
        finally:
            budget_exempt.reset(tok)
    branch = branches.for_action(root, deps, kind)  # may start a new branch first
    cp = deps.checkpoint(format_comment(kind, read_pos(root), label, branch))
    feed_of(deps).step("checkpoint", f"Saved a checkpoint before: {label}")
    return cp


def commit(root: Path) -> None:
    write_pos(root, read_pos(root) + 1)


def timeline(deps, root: Path | None = None) -> Timeline:
    """The live timeline of the current branch (branch 1 when no workspace root is given)."""
    if root is None:
        return build_timeline(deps.list_checkpoints())
    return branches.timeline(root, deps)


def _timeline_or_none(deps, root: Path | None = None) -> Timeline | None:
    try:
        return timeline(deps, root)
    except Exception as e:  # bad sprite-env output, sprite-env missing, ...
        print(f"rewind: listing checkpoints failed: {e!r}", file=sys.stderr, flush=True)
        return None


def _where(t: Timeline, pos: int, back: bool) -> str:
    """Where a jump to `pos` lands, in words. A named checkpoint changes no files, so the
    point before it and the point after it are both simply that checkpoint."""
    point, prev = t.get(pos), t.get(pos - 1)
    named = [p for p in ((point, prev) if back else (prev, point)) if p and p.kind == "checkpoint"]
    if named:
        return f"{'back' if back else 'forward'} to your checkpoint “{named[0].action}”"
    if back:
        return f"back to before “{point.action}”" if point and point.action else "back to the start"
    return f"forward to after “{prev.action}”" if prev and prev.action else "forward"


def travel(root: Path, deps, pos: int, _listed: Timeline | None = None,
           expect_id: str | None = None) -> str:
    """Restore the checkpoint for `pos` and return the reply.

    `expect_id` is the checkpoint id the user was offered (or clicked); if the point at
    `pos` is now a different checkpoint, nothing moves.

    `deps.restore` is only called when we really move; on a Sprite it restarts
    the machine, and pos.json comes back as whatever the checkpoint captured.
    """
    current = read_pos(root)
    t = _listed if _listed is not None else _timeline_or_none(deps, root)
    if t is None:
        return TIMELINE_ERROR
    if pos == current:
        return ALREADY_THERE
    if t.get(pos) is None:
        return NOT_ON_TIMELINE
    if expect_id is not None and t.get(pos).id != expect_id:
        return STALE_POINT
    # Capture where we are now, then look the target up again on the fresh list
    # so the mark is part of the history we travel within.
    target = t.get(pos).action
    begin(root, deps, "mark", f"Before restoring to “{target}”" if target
          else "Before restoring to the start")
    t = _timeline_or_none(deps, root)
    if t is None:
        return TIMELINE_ERROR
    point = t.get(pos)
    if point is None:
        return NOT_ON_TIMELINE
    reply = f"Going {_where(t, pos, pos < current)}."
    deps.restore(point.id)
    return reply


NO_DEMO = "No demo starting point has been saved."


def reset_demo(root: Path, deps) -> str:
    """Travel to the saved demo-start checkpoint (even if it is no longer on the live timeline)."""
    t = _timeline_or_none(deps, root)
    if t is None:
        return TIMELINE_ERROR
    point = t.demo_start()
    if point is None:
        return NO_DEMO
    begin(root, deps, "mark", "Before resetting the demo")  # the state we leave stays reachable
    branches.restore_as(root, deps, point.id, point.branch)
    return "Resetting to the demo starting point."


def _step(root: Path, deps, delta: int, nothing: str) -> str:
    t = _timeline_or_none(deps, root)
    if t is None:
        return TIMELINE_ERROR
    target = read_pos(root) + delta
    if t.get(target) is None:
        return nothing
    return travel(root, deps, target, _listed=t)


def undo(root: Path, deps) -> str:
    return _step(root, deps, -1, NOTHING_MSG)


def redo(root: Path, deps) -> str:
    return _step(root, deps, +1, NOTHING_REDO)


def pick_point(request: str, deps, current: int, root: Path | None = None) -> int | None:
    """Ask Claude which timeline point the request means; only a real, other point survives."""
    t = _timeline_or_none(deps, root)
    if t is None:
        return None
    lines = "\n".join(json.dumps({"pos": p.pos, "action": p.action, "time": p.time},
                                 ensure_ascii=False) for p in t.points)
    prompt = (
        "Which point in the timeline does the request mean? Each line is a point: the state "
        'at "pos" is the state BEFORE its "action" ran (a null action means the latest state). '
        'Reply with JSON only, in the form {"pos": <number>}, or {"pos": null} if you are '
        f"not sure.\n\nRequest: {request}\nCurrent pos: {current}\n\nTimeline:\n{lines}"
    )
    try:
        text = deps.run_claude(prompt)
        data, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
        pos = data["pos"]
    except ClaudeLimit:
        raise
    except Exception:  # junk, prose, a failed call
        return None
    if type(pos) is not int or pos == current or t.get(pos) is None:
        return None
    return pos


def travel_offer(request: str, root: Path, deps) -> dict:
    """A chat reply offering a jump in time. Nothing moves until the user clicks Go (/travel)."""
    current = read_pos(root)
    pos = pick_point(request, deps, current, root)
    t = _timeline_or_none(deps, root) if pos is not None else None
    point = t.get(pos) if t else None
    if point is None:
        return {"kind": "answer", "reply": NO_POINT}
    where = _where(t, pos, pos < current)
    return {"kind": "travel_offer", "pos": pos, "id": point.id,
            "reply": f"I'll take you {where}. Go?"}


def history(root: Path, deps) -> str:
    """Summarise what Rewind has done up to now; a plain list if Claude can't."""
    t = _timeline_or_none(deps, root)
    if t is None:
        return TIMELINE_ERROR
    current = read_pos(root)
    done = [p for p in t.points if p.pos < current and p.action]
    if not done:
        return NO_HISTORY
    plain = "\n".join(f"- {p.action}" for p in done)
    fallback = f"Here's what I've done:\n{plain}"
    try:
        prompt = ("Summarise, briefly and in friendly first person, what I have done so far, "
                  "using only this list (oldest first).\n\n" + plain)
        return deps.run_claude(prompt).strip() or fallback
    except ClaudeLimit:
        raise
    except Exception as e:
        print(f"rewind: history summary failed: {e!r}", file=sys.stderr, flush=True)
        return fallback
