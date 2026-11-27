"""Proposed changes: I suggest, you approve, and only then does anything happen.

A proposal is `{token, title, actor, kind, items}`; each item is
`{id, op: "move"|"rename"|"trash"|"edit", path, to?, new_text?, diff?, reason}`. Proposals live in server memory for
TTL seconds. What apply needs but the browser must not see (extraction results, content
hashes) is kept beside the proposal as `extra`.
"""
from __future__ import annotations

import json
import shutil
import threading
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Callable

from rewind import history, jobs, work
from rewind.activity import of as feed_of
from rewind.actions import begin, commit, count
from rewind.limits import ClaudeLimit, RateLimited
from rewind.state import load_manifest

TTL = 600
EXPIRED = "That request expired — ask me again."
NOTHING_APPLIED = "I didn't change anything — those documents changed since I suggested it."
NO_SUGGESTIONS = "I looked through your documents and they already look tidy to me."
MAX_ITEMS = 50
REASON_CHARS = 120

GONE = "it isn't there any more"
CHANGED = "it changed since I suggested this"
TAKEN = "something else is already at the new path"
BAD_TARGET = "the new path isn't allowed"


class Store:
    """Pending proposals by token, each with a TTL (like the old delete confirms)."""

    def __init__(self):
        self._items: dict[str, tuple[dict, dict, float]] = {}
        self._lock = threading.Lock()

    def put(self, proposal: dict, extra: dict | None = None) -> dict:
        now = time.time()
        token = uuid.uuid4().hex
        proposal = {**proposal, "token": token}
        with self._lock:
            for t in [t for t, (_, _, exp) in self._items.items() if exp <= now]:
                del self._items[t]
            self._items[token] = (proposal, extra or {}, now + TTL)
        return proposal

    def get(self, token: str) -> tuple[dict, dict] | None:
        with self._lock:
            entry = self._items.get(token)
            if entry is None:
                return None
            if entry[2] <= time.time():
                del self._items[token]
                return None
            return entry[0], entry[1]

    def pending(self) -> int:
        """How many proposals are still waiting (not expired)."""
        now = time.time()
        with self._lock:
            return sum(1 for _, _, exp in self._items.values() if exp > now)

    def pop(self, token: str) -> None:
        with self._lock:
            self._items.pop(token, None)


def _norm(p) -> str | None:
    """A clean relative posix path, or None for anything odd."""
    if not isinstance(p, str) or not p.strip() or "\x00" in p:
        return None
    pp = PurePosixPath(p.strip().replace("\\", "/"))
    if pp.is_absolute() or ".." in pp.parts or not pp.parts:
        return None
    if any(part.startswith(".") or part != part.strip() for part in pp.parts):
        return None
    return pp.as_posix()


def check_target(root: Path, src: str, to, taken: set[str]) -> tuple[str | None, str | None]:
    """(normalised target, None) if `src` may move to `to`, else (None, why not).
    The target must be under filed/, keep the extension, and not collide with anything on
    disk or already claimed in this batch (`taken`, lower-case)."""
    t = _norm(to)
    if t is None or not t.startswith("filed/") or len(PurePosixPath(t).parts) < 2:
        return None, BAD_TARGET
    if t.lower() in work.PROTECTED or t == src:
        return None, BAD_TARGET
    if PurePosixPath(t).suffix.lower() != PurePosixPath(src).suffix.lower():
        return None, BAD_TARGET
    target = root / t
    try:
        if not target.resolve().is_relative_to((root / "filed").resolve()):
            return None, BAD_TARGET
        if t.lower() in taken or target.exists():
            return None, TAKEN
        for parent in target.parents:
            if parent == root:
                break
            if parent.exists() and not parent.is_dir():
                return None, TAKEN
    except (OSError, ValueError, RuntimeError):
        return None, BAD_TARGET
    return t, None


def _shas(root: Path, paths) -> dict[str, str]:
    out = {}
    for p in paths:
        try:
            out[p] = history.file_sha(root / p)
        except OSError:
            pass
    return out


# ---- making proposals ----

def sort_proposal(plan: jobs.SortPlan) -> tuple[dict, dict]:
    n = len(plan.items)
    proposal = {"title": f"File {count(n, 'document')}", "actor": "ai", "kind": "sort",
                "items": plan.items}
    return proposal, {"infos": plan.infos, "shas": plan.shas}


def trash_proposal(root: Path, paths: list[str],
                   reasons: dict[str, str] | None = None) -> tuple[dict, dict]:
    reasons = reasons or {}
    items = [{"id": f"i{n}", "op": "trash", "path": p,
              "reason": reasons.get(p, "You asked me to delete this")}
             for n, p in enumerate(paths, 1)]
    proposal = {"title": f"Move {count(len(items), 'document')} to the Trash", "actor": "ai",
                "kind": "trash", "items": items}
    return proposal, {"shas": _shas(root, paths)}


def _moves_title(items: list[dict], past: bool = False) -> str:
    n = count(len(items), "document")
    ops = {i["op"] for i in items}
    if ops == {"rename"}:
        return f"Renamed {n}" if past else f"Rename {n}"
    if ops == {"move"}:
        folders = {PurePosixPath(i["to"]).parent.as_posix() for i in items}
        where = f" to {PurePosixPath(folders.pop()).name}" if len(folders) == 1 else ""
        return (f"Moved {n}" if past else f"Move {n}") + where
    return f"Organised {n}" if past else f"Organise {n}"


def plan_organise(request: str, root: Path, deps) -> tuple[dict, dict]:
    """Ask Claude (no tools) how to move or rename filed documents; keep only valid items."""
    root = Path(root)
    listing = work._listing(root)
    recs = {r.get("path"): r for r in load_manifest(root).values()}
    lines = [f"- {p} ({recs.get(p, {}).get('title') or 'untitled'}"
             f"{'; ' + recs[p]['category'] if recs.get(p, {}).get('category') else ''})"
             for p in listing]
    items: list[dict] = []
    if lines:
        prompt = (
            "You help keep a folder of personal documents tidy. Suggest moves (to a better "
            "folder) or renames (a clearer file name) for the documents below, only where it "
            "clearly helps. Every new path must start with filed/ and keep the file's extension. "
            'Reply with JSON only, in the form {"items": [{"op": "move" or "rename", '
            '"path": "filed/...", "to": "filed/...", "reason": "a few words"}]}. '
            'Use {"items": []} if nothing needs changing.\n\n'
            f"Request: {request}\n\nDocuments:\n" + "\n".join(lines)
        )
        try:
            text = deps.run_claude(prompt)
            data, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
            raw = data.get("items") if isinstance(data, dict) else None
        except (RateLimited, ClaudeLimit):
            raise
        except Exception:  # junk, prose, a failed call: nothing is proposed
            raw = None
        items = validate_moves(root, raw if isinstance(raw, list) else [], listing)
    proposal = {"title": _moves_title(items) if items else "No changes", "actor": "ai",
                "kind": "organise", "items": items}
    return proposal, {"shas": _shas(root, [i["path"] for i in items])}


EDIT_BINARY = "I can only edit text documents (.md and .txt) — this one is a different kind of file."
EDIT_GONE = "I can't find that document."
EDIT_TOO_BIG = "That document is too long for me to edit."
EDIT_NO_PICK = "Which document should I edit? Name one text document (.md or .txt)."
EDIT_NO_CHANGE = "I read it and I wouldn't change anything — it already says that."
MAX_EDIT_BYTES = 100_000


def edit_check(root: Path, path) -> tuple[str | None, str | None, int]:
    """(canonical path, None, 200) if `path` is a filed text document I may edit,
    else (None, why not, http status)."""
    root = Path(root)
    found = work._canonical(root, [path])
    if not found:
        return None, EDIT_GONE, 404
    if not work.is_text_path(found[0]):
        return None, EDIT_BINARY, 415
    try:
        if (root / found[0]).stat().st_size > MAX_EDIT_BYTES:
            return None, EDIT_TOO_BIG, 413
    except OSError:
        return None, EDIT_GONE, 404
    return found[0], None, 200


def _strip_fence(text: str) -> str:
    t = text.strip()
    if t.startswith("```") and t.endswith("```") and t.count("```") == 2:
        t = t.split("\n", 1)[1] if "\n" in t else ""
        t = t[:-3].rstrip("\n")
    return t


def plan_edit(root: Path, deps, path: str, instruction: str) -> tuple[dict, dict] | str:
    """Ask Claude (no tools) for the new full text of a filed .md/.txt document. Returns the
    (proposal, extra), or a message when nothing should be proposed."""
    from rewind.workspace import diff_lines

    root = Path(root)
    rel, why, _status = edit_check(root, path)
    if rel is None:
        return why
    f = root / rel
    try:
        old = f.read_bytes().decode("utf-8")
    except (OSError, ValueError):
        return EDIT_BINARY
    prompt = (
        "Edit the document below as the user asks. Change only what the request needs and "
        "keep everything else exactly as it is. Reply with the complete new text of the "
        "document only: no commentary, no code fence.\n\n"
        f"Request: {instruction}\n\nDocument ({rel}):\n{old}"
    )
    new = _strip_fence(deps.run_claude(prompt))
    if len(new.encode("utf-8")) > 2 * MAX_EDIT_BYTES:
        return EDIT_TOO_BIG
    if not new.strip():
        return EDIT_NO_CHANGE
    if old.endswith("\n") and not new.endswith("\n"):
        new += "\n"
    if new == old:
        return EDIT_NO_CHANGE
    reason = " ".join(str(instruction).split())[:REASON_CHARS]
    item = {"id": "i1", "op": "edit", "path": rel, "new_text": new,
            "diff": diff_lines(old, new), "reason": reason}
    proposal = {"title": f"Edit {PurePosixPath(rel).name}", "actor": "ai", "kind": "edit",
                "items": [item]}
    return proposal, {"shas": _shas(root, [rel])}


def validate_moves(root: Path, raw: list, listing: list[str]) -> list[dict]:
    """Claude's suggested items, keeping only real filed documents with allowed targets."""
    items, taken, sources = [], set(), set()
    for it in raw[:MAX_ITEMS]:
        if not isinstance(it, dict) or it.get("op") not in ("move", "rename"):
            continue
        src = work._canonical(root, [it.get("path")], listing)
        if not src or src[0] in sources:
            continue
        to, _why = check_target(root, src[0], it.get("to"), taken)
        if to is None:
            continue
        taken.add(to.lower())
        sources.add(src[0])
        same_dir = PurePosixPath(to).parent == PurePosixPath(src[0]).parent
        reason = it.get("reason") if isinstance(it.get("reason"), str) else ""
        items.append({"id": f"i{len(items) + 1}", "op": "rename" if same_dir else "move",
                      "path": src[0], "to": to, "reason": " ".join(reason.split())[:REASON_CHARS]})
    return items


# ---- applying ----

def revalidate(root: Path, proposal: dict, extra: dict, chosen: list[dict]):
    """Split the chosen items into (still valid, skipped) — Review Focus 3."""
    shas = extra.get("shas") or {}
    listing = work._listing(root) if proposal.get("kind") != "sort" else None
    valid, skipped, taken = [], [], set()
    for it in chosen:
        path = it["path"]
        f = root / path
        why = None
        if not f.is_file() or (listing is not None and path not in listing):
            why = GONE
        else:
            try:
                if path in shas and history.file_sha(f) != shas[path]:
                    why = CHANGED
            except OSError:
                why = GONE
        if why is None and it["op"] in ("move", "rename"):
            to, why = check_target(root, path, it.get("to"), taken)
            if to is not None:
                taken.add(to.lower())
        if why:
            skipped.append({"id": it["id"], "path": path, "reason": why})
        else:
            valid.append(it)
    return valid, skipped


def _apply_moves(root: Path, deps, proposal: dict, items: list[dict]) -> str:
    moves = sum(1 for i in items if i["op"] == "move")
    renames = len(items) - moves
    kind = "move" if moves > renames else "rename" if renames > moves else "organise"
    label = _moves_title(items, past=True)
    cp = begin(root, deps, kind, label)
    try:
        changes, mapping = [], {}
        try:
            for it in items:
                src, dst = root / it["path"], root / it["to"]
                sha = history.store_blob(root, src)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                work._prune_empty(src.parent, root / "filed")
                renamed = src.parent == dst.parent
                feed_of(deps).step("rename" if renamed else "move",
                                   f"Renamed {src.name} to {dst.name}" if renamed
                                   else f"Moved {src.name} to {dst.parent.name}", it["to"])
                changes.append(history.Change(it["path"], it["to"], sha, sha))
                mapping[it["path"]] = it["to"]
        finally:  # keep the manifest and the log in step with what really moved
            if changes:
                work.repath(root, deps, mapping)
                history.record(root, actor=proposal.get("actor", "ai"), kind=kind, label=label,
                               checkpoint=cp, changes=changes,
                               meta={"proposal_title": proposal.get("title", "")})
    finally:
        commit(root)
    return f"Done — {label[:1].lower()}{label[1:]}."


def _apply_edit(root: Path, deps, proposal: dict, items: list[dict]) -> str:
    """Write the approved new text: one checkpoint, one edit event per file."""
    done = []
    for it in items:
        rel = it["path"]
        name = PurePosixPath(rel).name
        label = f"Edited {name}"
        cp = begin(root, deps, "edit", label)
        try:
            before, after = work.write_content(root, deps, rel, it["new_text"].encode("utf-8"))
            feed_of(deps).step("edit", f"Edited {name}", rel)
            history.record(root, actor=proposal.get("actor", "ai"), kind="edit", label=label,
                           checkpoint=cp, changes=[history.Change(rel, rel, before, after)],
                           meta={"proposal_title": proposal.get("title", ""),
                                 "instruction": it.get("reason", "")})
            done.append(name)
        finally:
            commit(root)
    return f"Done — I edited {', '.join(done)}. You can rewind it any time."


def _skipped_note(skipped: list[dict]) -> str:
    if not skipped:
        return ""
    names = ", ".join(PurePosixPath(s["path"]).name for s in skipped)
    return f" I skipped {count(len(skipped), 'item')} that changed since I suggested it: {names}."


def apply(root: Path, deps, proposal: dict, extra: dict, item_ids,
          on_event: Callable[[dict], None] = lambda e: None) -> dict:
    """Apply the chosen items ("all" or a list of ids): re-validate, one checkpoint, the
    changes, one event, commit. Returns {reply, applied, skipped}."""
    root = Path(root)
    items = proposal.get("items") or []
    if item_ids == "all":
        chosen = list(items)
    else:
        wanted = set(item_ids) if isinstance(item_ids, list) else set()
        chosen = [i for i in items if i["id"] in wanted]
    valid, skipped = revalidate(root, proposal, extra, chosen)
    if not valid:
        return {"reply": NOTHING_APPLIED if chosen else "You didn't pick anything to change.",
                "applied": [], "skipped": skipped}
    kind = proposal.get("kind")
    if kind == "sort":
        res = jobs.apply_sort(root, deps, valid, extra.get("infos") or {},
                              proposal.get("title", ""), on_event)
        reply = f"Sorted {count(len(res.moves), 'document')} into folders."
        if res.needs_review:
            reply += f" {len(res.needs_review)} need a human look."
        reply += " Your deadline list is at filed/deadlines.md."
    elif kind == "trash":
        reply = work.trash_paths(root, deps, [i["path"] for i in valid],
                                 proposal.get("actor", "ai"),
                                 meta={"proposal_title": proposal.get("title", "")})
    elif kind == "edit":
        reply = _apply_edit(root, deps, proposal, valid)
    else:
        reply = _apply_moves(root, deps, proposal, valid)
    return {"reply": reply + _skipped_note(skipped), "applied": [i["id"] for i in valid],
            "skipped": skipped}
