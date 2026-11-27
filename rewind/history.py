"""The operation history: an append-only event log plus a content-addressed blob store.

state/events.jsonl holds one JSON event per line, oldest first. Every file an event
touches is copied once into state/blobs/<sha256>, so any version can be shown or
restored later.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

KINDS = ("upload", "organise", "move", "rename", "edit", "create", "trash", "recover",
         "purge", "revert", "checkpoint")
# Generated from the manifest; revert skips these and regenerates them instead of restoring blobs.
DERIVED = {"filed/deadlines.md", "filed/deadlines.ics"}
ACTORS = ("you", "ai")
_ID_RE = re.compile(r"^e(\d+)$")


@dataclass
class Change:
    before: str | None
    after: str | None
    sha_before: str | None
    sha_after: str | None


def _log(root: Path) -> Path:
    return Path(root) / "state" / "events.jsonl"


def file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def store_blob(root: Path, path: Path) -> str:
    """Copy the file into state/blobs/<sha256> (once) and return the hash."""
    path = Path(path)
    sha = file_sha(path)
    dst = Path(root) / "state" / "blobs" / sha
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(sha + ".tmp")
        shutil.copyfile(path, tmp)
        os.replace(tmp, dst)
    return sha


def events(root: Path) -> list[dict]:
    """Every event, oldest first. A missing log is empty; corrupt lines are skipped."""
    try:
        text = _log(root).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            out.append(e)
    return out


def _next_id(evs: list[dict]) -> str:
    top = 0
    for e in evs:
        m = _ID_RE.match(str(e.get("id", "")))
        if m:
            top = max(top, int(m.group(1)))
    return f"e{top + 1}"


def record(root: Path, *, actor: str, kind: str, label: str, changes: list[Change],
           checkpoint: str | None, meta: dict | None = None) -> dict:
    """Append one event to the log and return it."""
    if actor not in ACTORS:
        raise ValueError(f"unknown actor: {actor!r}")
    if kind not in KINDS:
        raise ValueError(f"unknown kind: {kind!r}")
    event = {
        "id": _next_id(events(root)),
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "actor": actor,
        "kind": kind,
        "label": label,
        "checkpoint": checkpoint,
        "changes": [asdict(c) if isinstance(c, Change) else dict(c) for c in changes],
        "meta": meta or {},
    }
    f = _log(root)
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a+b") as fh:
        size = fh.seek(0, os.SEEK_END)
        torn = False
        if size > 0:
            fh.seek(size - 1)
            torn = fh.read(1) != b"\n"
        fh.seek(0, os.SEEK_END)
        fh.write((b"\n" if torn else b"") + (json.dumps(event) + "\n").encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
    return event


def versions(root: Path, path: str) -> list[dict]:
    """The document at `path`, followed back through moves and renames; newest first."""
    out = []
    cur: str | None = path
    for e in reversed(events(root)):
        if cur is None:
            break
        for c in e.get("changes", []):
            if c.get("after") == cur:
                out.append({"event_id": e.get("id"), "time": e.get("time"),
                            "actor": e.get("actor"), "kind": e.get("kind"),
                            "label": e.get("label"), "path": cur, "sha": c.get("sha_after")})
                cur = c.get("before")
                break
    return out


# ---- operation revert ----

NO_EVENT = "I couldn't find that change in my history."
ALREADY = "I already rewound that."
CANT = "That one can't be rewound on its own — use the timeline to go back instead."
NOTHING = "There's nothing I can rewind in that one."
ALL_CHANGED = "I couldn't rewind that — every file in it has changed since, so I left them alone."
NO_AI = "I haven't changed anything that I can rewind yet."
UNREVERTABLE = {"purge", "checkpoint"}
_ROOTS = ("filed", "inbox", "trash")


def _reverted(evs: list[dict]) -> set:
    """Ids of events a revert has already reversed (a group revert lists several)."""
    out: set = set()
    for e in evs:
        if e.get("kind") == "revert" and isinstance(e.get("meta"), dict):
            r = e["meta"].get("reverts")
            if isinstance(r, list):
                out.update(x for x in r if isinstance(x, str))
            elif isinstance(r, str):
                out.add(r)
    return out


def _safe(rel) -> bool:
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel:
        return False
    p = PurePosixPath(rel)
    return (not p.is_absolute() and ".." not in p.parts and len(p.parts) > 1
            and p.parts[0] in _ROOTS)


def _matches(root: Path, rel: str, sha) -> bool:
    f = Path(root) / rel
    try:
        return f.is_file() and file_sha(f) == sha
    except OSError:
        return False


def _undo_change(root: Path, deps, c: dict, rev_id: str, records: dict) -> Change:
    """Reverse one change whose "after" still matches the disk; returns the reverse change.
    `records`: manifest records the event saved (a put-back), by their filed path."""
    from rewind import work
    from rewind.filing import _unique

    before, after, sha = c.get("before"), c["after"], c.get("sha_after")
    if before is None or before.startswith("trash/"):
        # created (upload, draft) or recovered: it goes to the Trash, never hard-deleted
        return Change(after, work.trash_one(root, deps, after, rev_id), sha, sha)
    if before == after:  # edited: put the earlier bytes back
        f = root / after
        tmp = f.with_name(f.name + ".rewind-tmp")
        shutil.copyfile(root / "state" / "blobs" / c["sha_before"], tmp)
        os.replace(tmp, f)
        work.refresh_text_record(root, deps, after)  # search must see the restored text
        return Change(after, after, sha, c["sha_before"])
    dst = _unique(root / before)  # never overwrite whatever is at the old path now
    new_rel = dst.relative_to(root).as_posix()
    if after.startswith("trash/"):  # trashed: recover it (record, vector, deadlines)
        work.recover_to(root, deps, after, dst)
        return Change(after, new_rel, sha, sha)
    src = root / after
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    if after.startswith("filed/"):
        work._prune_empty(src.parent, root / "filed")
        if new_rel.startswith("filed/"):
            work.repath(root, deps, {after: new_rel})
        else:  # back out of filed/ (e.g. to the inbox): it is no longer a filed document
            work._forget(root, deps, [after])
    elif new_rel.startswith("filed/") and isinstance(records.get(before), dict):
        work.restore_record(root, deps, records[before], new_rel)  # a put-back undone
    return Change(after, new_rel, sha, sha)


def _plan(root: Path, ev: dict) -> tuple[list[dict], list[str]]:
    """The changes of `ev` that can be reversed now (newest first), and the paths to skip."""
    todo, skipped = [], []
    for c in reversed(ev.get("changes") or []):
        if not isinstance(c, dict):
            continue
        before, after = c.get("before"), c.get("after")
        if before in DERIVED or after in DERIVED:
            continue
        if not _safe(after) or (before is not None and not _safe(before)):
            if after or before:
                skipped.append(after or before)
            continue
        if not _matches(root, after, c.get("sha_after")) or (
                before == after and not (root / "state" / "blobs" / str(c.get("sha_before"))).is_file()):
            skipped.append(after)
            continue
        todo.append(c)
    return todo, skipped


def _records(ev: dict) -> dict:
    meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
    return meta.get("records") if isinstance(meta.get("records"), dict) else {}


def _feed_restore(deps, c: dict) -> None:
    from rewind.activity import of
    path = str(c.get("before") or c.get("after") or "")
    of(deps).step("restore", f"Put back {Path(path).name}", path or None)


def revert(root: Path, deps, event_id: str) -> str:
    """Reverse one event's changes, newest first, but only where the disk still matches the
    event's "after" state (Review Focus 1); anything changed later is skipped and reported.
    Derived files (deadlines.md/.ics) are regenerated from the manifest, never restored."""
    from rewind import work
    from rewind.actions import begin, commit, count

    root = Path(root)
    evs = events(root)
    ev = next((e for e in evs if e.get("id") == event_id), None)
    if ev is None:
        return NO_EVENT
    if ev.get("kind") in UNREVERTABLE:
        return CANT
    if event_id in _reverted(evs):
        return ALREADY
    todo, skipped = _plan(root, ev)
    if not todo:
        return ALL_CHANGED if skipped else NOTHING
    what = ev.get("label") or ev.get("kind")
    label = f"Reverted: {what}"
    rev_id = _next_id(evs)  # the id the revert event gets (callers hold the action lock)
    records = _records(ev)
    cp = begin(root, deps, "revert", label)
    done: list[Change] = []
    try:
        try:
            for c in todo:
                done.append(_undo_change(root, deps, c, rev_id, records))
                _feed_restore(deps, c)
        finally:
            work.refresh_deadlines(root)
            record(root, actor="you", kind="revert", label=label, checkpoint=cp, changes=done,
                   meta={"reverts": event_id, "skipped": skipped})
    finally:
        commit(root)
    reply = f"I rewound “{what}” — {count(len(done), 'file')} put back."
    if skipped:
        reply += (f" I left {count(len(skipped), 'file')} alone because "
                  f"{'it has' if len(skipped) == 1 else 'they have'} changed since: "
                  + ", ".join(skipped) + ".")
    return reply


def _revertable(e: dict, done: set) -> bool:
    changes = [c for c in e.get("changes") or [] if isinstance(c, dict)]
    return (e.get("kind") not in UNREVERTABLE | {"revert"} and e.get("id") not in done
            and any(c.get("before") not in DERIVED and c.get("after") not in DERIVED
                    for c in changes))


def ai_run_since_last_you(root: Path) -> list[str]:
    """Ids of the newest consecutive AI events not yet reversed, newest first, stopping at the
    first event the user made (a reverted AI event inside the run is passed over)."""
    evs = events(root)
    done = _reverted(evs)
    out = []
    for e in reversed(evs):
        if e.get("actor") == "you":
            meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
            if e.get("kind") == "revert" and isinstance(meta.get("reverts"), str):
                continue  # a single undo doesn't end the AI's run
            break
        if e.get("actor") == "ai" and _revertable(e, done):
            out.append(e["id"])
    return out


def ai_today(root: Path, day: str | None = None) -> list[str]:
    """Ids of today's AI events not yet reversed, newest first. `day` is a UTC date
    (YYYY-MM-DD); it defaults to today."""
    day = day or datetime.now(timezone.utc).date().isoformat()
    evs = events(root)
    done = _reverted(evs)
    return [e["id"] for e in reversed(evs)
            if e.get("actor") == "ai" and str(e.get("time", "")).startswith(day)
            and _revertable(e, done)]


def _num(e: dict) -> int:
    m = _ID_RE.match(str(e.get("id", "")))
    return int(m.group(1)) if m else 0


def revert_group(root: Path, deps, event_ids: list[str]) -> str:
    """Reverse several events, newest first, under ONE checkpoint and ONE revert event. The
    per-change rules are `revert`'s: a file changed since is skipped and counted. Each event is
    planned just before it is undone, so it sees what the newer events' reversals put back."""
    from rewind import work
    from rewind.actions import begin, commit, count

    root = Path(root)
    evs = events(root)
    done_ids = _reverted(evs)
    by_id = {e.get("id"): e for e in evs}
    chosen = sorted((by_id[i] for i in dict.fromkeys(event_ids)
                     if i in by_id and by_id[i].get("kind") not in UNREVERTABLE | {"revert"}
                     and i not in done_ids), key=_num, reverse=True)
    if not chosen:
        return NO_AI
    label = f"Rewound {count(len(chosen), 'operation')}"
    rev_id = _next_id(evs)
    cp = None
    changes: list[Change] = []
    reverted: list[str] = []
    skipped: list[str] = []
    try:
        for ev in chosen:
            todo, skip = _plan(root, ev)
            skipped += skip
            if not todo:
                continue
            if cp is None:
                cp = begin(root, deps, "revert", label)
            reverted.append(ev["id"])
            for c in todo:
                changes.append(_undo_change(root, deps, c, rev_id, _records(ev)))
                _feed_restore(deps, c)
    finally:
        if cp is not None:
            try:
                work.refresh_deadlines(root)
                record(root, actor="you", kind="revert", label=label, checkpoint=cp,
                       changes=changes, meta={"reverts": reverted, "skipped": skipped})
            finally:
                commit(root)
    if cp is None:
        return ALL_CHANGED if skipped else NOTHING
    n = len(reverted)
    reply = (f"All {n} operation{'s' if n != 1 else ''} reversed. "
             "Your documents and folders are back the way they were.")
    if skipped:
        reply += f" I skipped {len(skipped)} file{'s' if len(skipped) != 1 else ''} that changed since."
    return reply


def revert_last(root: Path, deps) -> str:
    """Revert the newest AI event that hasn't been reverted yet."""
    evs = events(root)
    done = _reverted(evs)
    for e in reversed(evs):
        if e.get("actor") == "ai" and _revertable(e, done):
            return revert(root, deps, e["id"])
    return NO_AI
