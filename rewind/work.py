"""Things Rewind does on request: draft letters, trash and recover documents, named checkpoints."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from rewind import calendar, history
from rewind.activity import of as feed_of
from rewind.actions import begin, commit, count
from rewind.limits import ClaudeLimit, RateLimited, limit_message, rate_reply
from rewind.filing import _unique, deadline_rows, slugify, write_deadlines
from rewind.state import _write_atomic, load_manifest, save_manifest

PROTECTED = ("filed/deadlines.md", "filed/deadlines.ics")
REPLY_CHARS = 600
LABEL_CHARS = 60
GONE = "Those documents are already gone."
NOT_IN_TRASH = "That isn't in the Trash any more."
TRASH_EMPTY = "The Trash is already empty."
FRESH_LABEL = "Started fresh"
NOTHING_TO_CLEAR = "There's nothing to clear — your workspace is already empty."
PURGE_LABEL = "Emptied the Trash"
PURGE_REPLY = ("Emptied the Trash. These documents have left the Trash; you can still rewind "
               "the timeline to before this step.")
CHECKPOINT_NAME_CHARS = 60
PUT_BACK_NO_PICK = "I couldn't tell which documents you mean — try naming them."


def _listing(root: Path) -> list[str]:
    """Every real file under filed/ (except the generated deadlines files), as filed/... paths."""
    filed = root / "filed"
    if not filed.is_dir():
        return []
    base = filed.resolve()
    out = []
    for f in sorted(filed.rglob("*")):
        try:
            ok = f.is_file() and f.resolve().is_relative_to(base)
        except (OSError, ValueError):
            ok = False
        rel = f.relative_to(root).as_posix()
        if ok and rel.lower() not in PROTECTED:
            out.append(rel)
    return out


def inbox_listing(root: Path) -> list[str]:
    """Every real, visible file under inbox/, as inbox/... paths."""
    inbox = root / "inbox"
    if not inbox.is_dir():
        return []
    base = inbox.resolve()
    out = []
    for f in sorted(inbox.rglob("*")):
        rel = f.relative_to(root)
        if any(part.startswith(".") for part in rel.parts[1:]):
            continue
        try:
            ok = f.is_file() and f.resolve().is_relative_to(base)
        except (OSError, ValueError):
            ok = False
        if ok:
            out.append(rel.as_posix())
    return out


def _canonical(root: Path, candidates, listing: list[str] | None = None) -> list[str]:
    """Map picked paths onto the exact spelling of listed files; drop the rest and duplicates."""
    known = {p.lower(): p for p in (listing if listing is not None else _listing(root))}
    out: dict[str, None] = {}
    for c in candidates:
        if not isinstance(c, str) or not c or chr(0) in c:
            continue
        rel = Path(c.replace("\\", "/"))
        if rel.is_absolute() or ".." in rel.parts:
            continue
        hit = known.get(rel.as_posix().lower())
        if hit:
            out[hit] = None
    return list(out)


def pick_paths(request: str, root: Path, deps) -> list[str]:
    """Ask Claude which filed documents the request means; only real filed/ files survive."""
    root = Path(root)
    listing = _listing(root)
    titles = {r.get("path"): r.get("title", "") for r in load_manifest(root).values()}
    lines = [f"- {rel} ({titles.get(rel) or 'untitled'})" for rel in listing]
    if not lines:
        return []
    prompt = (
        "Which of these documents does the request refer to? Reply with JSON only, "
        'in the form {"paths": ["filed/..."]}, using only the paths listed. '
        'Use {"paths": []} if you are not sure.\n\n'
        f"Request: {request}\n\nDocuments:\n" + "\n".join(lines)
    )
    try:
        text = deps.run_claude(prompt)
        start = text.index("{")
        data, _ = json.JSONDecoder().raw_decode(text[start:])
        paths = data["paths"]
        if not isinstance(paths, list):
            return []
        return _canonical(root, paths, listing)
    except (RateLimited, ClaudeLimit):
        raise
    except Exception:  # junk, prose, a failed call: nothing is picked
        return []


_VERB_RE = re.compile(r"^(?:draft|write|make|create|prepare)\s+(?:(?:me\s+)?(?:an?|the)\s+)?", re.I)


def _draft_label(request: str) -> str:
    """The request without its leading verb ("draft a notice" -> "Notice")."""
    text = request.strip()
    rest = _VERB_RE.sub("", text, count=1).strip() or text
    return rest[:1].upper() + rest[1:]


def draft(request: str, root: Path, deps, today: date) -> str:
    root = Path(root)
    try:
        found = deps.memory.search(request)
    except Exception as e:
        print(f"rewind: draft search failed: {e!r}", file=sys.stderr, flush=True)
        found = []
    hits = [h for h in found if h.get("path") and (root / h["path"]).exists()]
    docs = "\n\n".join(f"[{h['path']}]\n{h['text']}" for h in hits)
    prompt = (
        "Write the letter the user asks for, in markdown. Use only facts from the documents "
        "below (if any). Use placeholders like [Your name] and [Your address] for anything "
        "you don't know. Reply with the letter only.\n\n"
        f"Request: {request}\n\nDocuments:\n{docs or '(none)'}"
    )
    letter = deps.run_claude(prompt).strip()
    short = _draft_label(request)
    if len(short) > LABEL_CHARS:
        short = short[:LABEL_CHARS].rstrip() + "…"
    out = _unique(root / "filed" / "Drafts" / f"{today.isoformat()}_{slugify(request)[:40]}.md")
    cp = begin(root, deps, "draft", f"Drafted: {short}")
    rel = out.relative_to(root).as_posix()
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(letter, encoding="utf-8")
        history.record(root, actor="ai", kind="create", label=f"Drafted: {short}", checkpoint=cp,
                       changes=[history.Change(None, rel, None, history.store_blob(root, out))])
    finally:
        commit(root)
    return f"{letter[:REPLY_CHARS]}\n\nDownload the full letter: /download?path={rel}"


def _path_id(rel: str) -> str:
    return "doc-" + hashlib.sha1(rel.encode("utf-8")).hexdigest()[:16]


def refresh_deadlines(root: Path, manifest: dict | None = None) -> None:
    """Regenerate the derived deadline files (deadlines.md, an existing deadlines.ics)."""
    rows = deadline_rows(load_manifest(root) if manifest is None else manifest)
    write_deadlines(root, rows)
    calendar.refresh_ics(root, rows)


def repath(root: Path, deps, mapping: dict[str, str]) -> None:
    """Documents moved from old path to new path: their manifest records move along, under the
    new path-derived id (old vector deleted, new one upserted), so search keeps finding them."""
    if not mapping:
        return
    manifest = load_manifest(root)
    old_ids, moved = [], []
    for rid, rec in list(manifest.items()):
        new = mapping.get(rec.get("path"))
        if new is not None:
            del manifest[rid]
            old_ids.append(rid)
            moved.append({**rec, "path": new})
    for rec in moved:
        rid = _path_id(rec["path"])
        while rid in manifest:  # never overwrite a live record or vector
            rid += "x"
        rec["_id"] = rid
        manifest[rid] = rec
    save_manifest(root, manifest)
    try:  # the boot resync rebuilds Pinecone from the manifest
        if old_ids:
            deps.memory.delete(old_ids)
        if moved:
            deps.memory.upsert(moved)
    except Exception as e:
        print(f"rewind: memory repath failed: {e!r}", file=sys.stderr, flush=True)
    refresh_deadlines(root, manifest)


def restore_record(root: Path, deps, record: dict, rel: str) -> None:
    """Put a document's saved manifest record back, at `rel`, under a fresh path-derived id."""
    manifest = load_manifest(root)
    rid = _path_id(rel)
    while rid in manifest:  # never overwrite a live record or vector
        rid += "x"
    rec = {**record, "_id": rid, "path": rel}
    manifest[rid] = rec
    save_manifest(root, manifest)
    try:  # the boot resync rebuilds Pinecone from the manifest
        deps.memory.upsert([rec])
    except Exception as e:
        print(f"rewind: memory upsert failed: {e!r}", file=sys.stderr, flush=True)
    refresh_deadlines(root, manifest)


def _forget(root: Path, deps, paths: list[str]) -> None:
    """Drop the documents at `paths` from the manifest, Pinecone and the deadline files."""
    manifest = load_manifest(root)
    gone = [i for i, r in manifest.items() if r.get("path") in set(paths)]
    for i in gone:
        del manifest[i]
    save_manifest(root, manifest)
    if gone:
        try:
            deps.memory.delete(gone)
        except Exception as e:  # the boot resync rebuilds Pinecone from the manifest
            print(f"rewind: memory delete failed: {e!r}", file=sys.stderr, flush=True)
    refresh_deadlines(root, manifest)


def _original_names(root: Path) -> dict[str, str]:
    """filed path (lower-case) -> the inbox name it came from; the newest sort wins."""
    try:
        moves = json.loads((root / "journal" / "moves.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, str] = {}
    for m in moves if isinstance(moves, list) else []:
        if isinstance(m, list) and len(m) == 2 and all(isinstance(x, str) for x in m):
            name = Path(m[0].replace("\\", "/")).name
            if name:
                out[m[1].replace("\\", "/").lower()] = name
    return out


def put_back(request: str, root: Path, deps) -> str:
    """Move the picked documents back to the inbox and forget them. Nothing is destroyed."""
    root = Path(root)
    paths = pick_paths(request, root, deps)
    if not paths:
        return PUT_BACK_NO_PICK
    names = _original_names(root)
    label = f"Put {count(len(paths), 'document')} back in the inbox"
    cp = begin(root, deps, "restore-files", label)
    try:
        inbox = root / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        changes = []
        # kept in the event, so reverting the put-back can restore search for them
        dropped = {r["path"]: r for r in load_manifest(root).values() if r.get("path") in paths}
        for p in paths:
            src = root / p
            dst = _unique(inbox / names.get(p.lower(), src.name))
            shutil.move(str(src), str(dst))
            sha = history.store_blob(root, dst)
            changes.append(history.Change(p, dst.relative_to(root).as_posix(), sha, sha))
        _forget(root, deps, paths)
        history.record(root, actor="you", kind="move", label=label, checkpoint=cp, changes=changes,
                       meta={"records": dropped} if dropped else None)
    finally:
        commit(root)
    return (f"Put {count(len(paths), 'document')} back in your inbox. "
            'Say "sort my inbox" to file them again.')


def _trash_file(root: Path) -> Path:
    return root / "state" / "trash.json"


def _load_trash(root: Path) -> dict[str, dict]:
    try:
        data = json.loads(_trash_file(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_trash(root: Path, data: dict) -> None:
    _write_atomic(_trash_file(root), data)


def _prune_empty(start: Path, stop: Path) -> None:
    """Remove empty directories from `start` up to (not including) `stop`."""
    d = start
    while d != stop and stop in d.parents:
        try:
            d.rmdir()
        except OSError:
            return
        d = d.parent


def trash_paths(root: Path, deps, paths: list[str], actor: str, meta: dict | None = None,
                *, inbox: bool = False, label: str | None = None) -> str:
    """Move the files to trash/<event-id>/ and forget them. Recoverable until the Trash is
    emptied. Call only once the user approved it. inbox=True also accepts inbox/ files (they
    land under trash/<id>/inbox/ and Recover puts them back in the inbox); label overrides the
    event label."""
    root = Path(root)
    listing = _listing(root) + (inbox_listing(root) if inbox else [])
    paths = _canonical(root, paths, listing)
    if not paths:
        return GONE
    label = label or f"Moved {count(len(paths), 'document')} to Trash"
    cp = begin(root, deps, "trash", label)
    try:
        # the event recorded below gets this id (callers hold the app's action lock)
        event_id = history._next_id(history.events(root))
        records = {r.get("path"): dict(r) for r in load_manifest(root).values()}
        trash = _load_trash(root)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        changes = []
        moved: list[str] = []
        try:
            _move_to_trash(root, event_id, paths, records, trash, now, changes, moved)
        except BaseException:
            if moved:  # keep the manifest in step with what really reached the Trash
                _forget(root, deps, moved)
            raise
        for tp_ in paths:
            feed_of(deps).step("trash", f"Moved {Path(tp_).name} to the Trash", tp_)
        _forget(root, deps, paths)
        history.record(root, actor=actor, kind="trash", label=label, checkpoint=cp,
                       changes=changes, meta={**(meta or {}), "trash_id": event_id})
    finally:
        commit(root)
    return f"Moved {count(len(paths), 'document')} to Trash. You can recover them anytime."


def start_fresh(root: Path, deps) -> str:
    """One checkpointed action: every inbox and filed document goes to the Trash."""
    root = Path(root)
    paths = _listing(root) + inbox_listing(root)
    if not paths:
        return NOTHING_TO_CLEAR
    trash_paths(root, deps, paths, "you", inbox=True, label=FRESH_LABEL)
    return (f"Started fresh — {count(len(paths), 'document')} moved to the Trash. "
            "You can recover them anytime.")


def _move_to_trash(root, event_id, paths, records, trash, now, changes, moved) -> None:
    """Move each file; trash.json is written after every move so none goes untracked."""
    for p in paths:
        src = root / p
        sha = history.store_blob(root, src)
        if p.startswith("filed/"):
            sub = Path(p).relative_to("filed")
        elif p.startswith("inbox/"):
            sub = Path(p)  # trash/<id>/inbox/...: Recover knows where it came from
        else:
            sub = Path(p).name
        dst = _unique(root / "trash" / event_id / sub)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        tp = dst.relative_to(root).as_posix()
        trash[tp] = {"original": p, "record": records.get(p), "time": now, "event": event_id}
        changes.append(history.Change(p, tp, sha, sha))
        moved.append(p)
        _save_trash(root, trash)


def trash_one(root: Path, deps, rel: str, event_id: str) -> str:
    """Move one file (filed/ or inbox/) into trash/<event_id>/ and forget it; returns the trash
    path. The caller holds the checkpoint and records the event."""
    records = {r.get("path"): dict(r) for r in load_manifest(root).values()}
    trash = _load_trash(root)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    changes: list = []
    _move_to_trash(root, event_id, [rel], records, trash, now, changes, [])
    _forget(root, deps, [rel])
    return changes[0].after


def list_trash(root: Path) -> list[dict]:
    """What is in the Trash, newest first."""
    root = Path(root)
    out = []
    for tp, e in _load_trash(root).items():
        if not (root / tp).is_file():
            continue
        rec = e.get("record") or {}
        out.append({"trash_path": tp, "original": e.get("original", ""),
                    "title": rec.get("title") or Path(tp).name, "time": e.get("time", "")})
    out.sort(key=lambda x: x["time"], reverse=True)
    return out


def recover(root: Path, deps, trash_path: str) -> str:
    """Move a trashed document back to its original place (renamed if that is taken)."""
    root = Path(root)
    trash = _load_trash(root)
    entry = trash.get(trash_path)
    if entry is None or not (root / trash_path).is_file():
        return NOT_IN_TRASH
    src = root / trash_path
    original = str(entry.get("original") or f"filed/{src.name}")
    dst = _unique(root / original)
    new_rel = dst.relative_to(root).as_posix()
    label = f"Recovered {dst.name}"
    cp = begin(root, deps, "recover", label)
    try:
        sha = recover_to(root, deps, trash_path, dst)
        feed_of(deps).step("recover", f"Recovered {dst.name}", new_rel)
        history.record(root, actor="you", kind="recover", label=label, checkpoint=cp,
                       changes=[history.Change(trash_path, new_rel, sha, sha)])
    finally:
        commit(root)
    return f"Recovered {dst.name} to {Path(new_rel).parent.as_posix()}."


def recover_to(root: Path, deps, trash_path: str, dst: Path) -> str:
    """Move a trashed file to `dst` (a free path), restore its record and refresh deadlines;
    returns the file's sha. The caller holds the checkpoint and records the event."""
    trash = _load_trash(root)
    entry = trash.get(trash_path) or {}
    original = str(entry.get("original") or "")
    src = root / trash_path
    new_rel = dst.relative_to(root).as_posix()
    sha = history.store_blob(root, src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    _prune_empty(src.parent, root / "trash")
    manifest = load_manifest(root)
    record = entry.get("record")
    if record and new_rel.startswith("filed/"):
        rid = record.get("_id") or ""
        if not rid or rid in manifest or new_rel != original:
            # the id is derived from the path: never overwrite a live record or vector
            rid = _path_id(new_rel)
            while rid in manifest:
                rid += "x"
        record = {**record, "_id": rid, "path": new_rel}
        manifest[rid] = record
        save_manifest(root, manifest)
        try:
            deps.memory.upsert([record])
        except Exception as e:  # the boot resync rebuilds Pinecone from the manifest
            print(f"rewind: memory upsert failed: {e!r}", file=sys.stderr, flush=True)
    refresh_deadlines(root, manifest)
    trash.pop(trash_path, None)
    _save_trash(root, trash)
    return sha


def purge_trash(root: Path, deps) -> str:
    """Empty the Trash (the bytes stay in the history blobs, so the step can be rewound)."""
    root = Path(root)
    trash = _load_trash(root)
    if not trash and not (root / "trash").exists():
        return TRASH_EMPTY
    cp = begin(root, deps, "purge", PURGE_LABEL)
    try:
        changes = []
        for tp in trash:
            f = root / tp
            sha = history.store_blob(root, f) if f.is_file() else None
            changes.append(history.Change(tp, None, sha, None))
        shutil.rmtree(root / "trash", ignore_errors=True)
        _save_trash(root, {})
        history.record(root, actor="you", kind="purge", label=PURGE_LABEL, checkpoint=cp,
                       changes=changes)
    finally:
        commit(root)
    return PURGE_REPLY


def save_checkpoint(root: Path, deps, name: str) -> str:
    """A named point on the timeline; no files change."""
    root = Path(root)
    name = " ".join((name or "").split()).strip("\"'“”‘’ ")
    name = name[:CHECKPOINT_NAME_CHARS] or "Checkpoint"
    cp = begin(root, deps, "checkpoint", name)
    try:
        history.record(root, actor="you", kind="checkpoint", label=name, checkpoint=cp, changes=[])
    finally:
        commit(root)
    return f"Saved a checkpoint: “{name}”."


# ---- editing and restoring document content ----

TEXT_EXT = (".md", ".txt")
RECORD_TEXT_CHARS = 2000
RECORD_FIELDS = ("title", "party", "category", "date", "amount", "due_date", "summary")
BLOB_RE = re.compile(r"^[0-9a-f]{64}$")
RESTORE_GONE = "I can't find that document any more."
RESTORE_NO_VERSION = "I don't have that version of this document."
RESTORE_SAME = "It already is that version."


def is_text_path(path: str) -> bool:
    return Path(path).suffix.lower() in TEXT_EXT


def refresh_text_record(root: Path, deps, rel: str) -> None:
    """The file at `rel` just changed content: re-derive its manifest record's text and upsert.
    Binaries (and files with no record) are left alone."""
    if not is_text_path(rel):
        return
    manifest = load_manifest(root)
    rec = next((r for r in manifest.values() if r.get("path") == rel), None)
    if rec is None:
        return
    try:
        content = (root / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    head = " | ".join(str(rec[k]) for k in RECORD_FIELDS if rec.get(k))
    body = " ".join(content.split())[:RECORD_TEXT_CHARS]
    rec["text"] = " | ".join(p for p in (head, body) if p)
    save_manifest(root, manifest)
    try:  # the boot resync rebuilds Pinecone from the manifest
        deps.memory.upsert([rec])
    except Exception as e:
        print(f"rewind: memory upsert failed: {e!r}", file=sys.stderr, flush=True)


def write_content(root: Path, deps, rel: str, data: bytes) -> tuple[str, str]:
    """Replace the file's bytes (atomically), keeping both versions as blobs and the search
    record in step. Returns (sha before, sha after). The caller holds the checkpoint."""
    f = root / rel
    before = history.store_blob(root, f)
    tmp = f.with_name(f.name + ".rewind-tmp")
    tmp.write_bytes(data)
    os.replace(tmp, f)
    after = history.store_blob(root, f)
    refresh_text_record(root, deps, rel)
    feed_of(deps).step("memory", f"Updated memory for {Path(rel).name}", rel)
    return before, after


def _known_shas(root: Path, rel: str) -> set[str]:
    """Every content hash the document at `rel` has had, followed back through renames."""
    out: set[str] = set()
    cur: str | None = rel
    for e in reversed(history.events(root)):
        if cur is None:
            break
        for c in e.get("changes", []):
            if c.get("after") == cur:
                out.update(s for s in (c.get("sha_after"), c.get("sha_before")) if s)
                cur = c.get("before")
                break
    return out


def restore_version(root: Path, deps, path: str, sha: str) -> str:
    """Write an earlier version of a filed document back over it."""
    root = Path(root)
    found = _canonical(root, [path])
    if not found:
        return RESTORE_GONE
    rel = found[0]
    blob = root / "state" / "blobs" / str(sha)
    if not BLOB_RE.fullmatch(str(sha)) or not blob.is_file() or sha not in _known_shas(root, rel):
        return RESTORE_NO_VERSION
    if history.file_sha(root / rel) == sha:
        return RESTORE_SAME
    name = Path(rel).name
    label = f"Restored an earlier version of {name}"
    cp = begin(root, deps, "restore-files", label)
    try:
        before, after = write_content(root, deps, rel, blob.read_bytes())
        feed_of(deps).step("restore", f"Put back an earlier version of {name}", rel)
        history.record(root, actor="you", kind="edit", label=label, checkpoint=cp,
                       changes=[history.Change(rel, rel, before, after)],
                       meta={"restored_from": sha})
    finally:
        commit(root)
    return f"Done — {name} is back to that version."


_SUM_LEAD_RE = re.compile(
    r"^\s*(please\s+)?((can|could|would) you\s+)?(summari[sz]e|sum up|give me (a|an) (summary|overview)( of)?)\b",
    re.IGNORECASE)
_SUM_ALL_RE = re.compile(
    r"(all|everything|every|my\s+(documents|docs|files|paperwork)|documents|docs|files)"
    r"(\s+(of\s+)?(my\s+)?(documents|docs|files|paperwork))?", re.IGNORECASE)
_STOP = {"the", "my", "a", "an", "of", "for", "and", "to", "in", "on", "please", "me", "this", "that",
         "document", "documents", "doc", "docs", "file", "files", "all", "everything", "it"}
_SUM_CAP, _SUM_TEXT_CAP, _SUM_SRC_CAP = 60, 4000, 8


def _tokens(s: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in _STOP and len(t) > 1}


def _pick_record(rest: str, records: list[dict]) -> dict | None:
    want = _tokens(rest)
    if not want or _SUM_ALL_RE.fullmatch(rest.strip(" .!?")):
        return None
    best, best_score = None, 0
    for r in records:
        have = _tokens(" ".join([r.get("title", ""), r.get("party", ""),
                                 Path(r.get("path", "")).stem.replace("_", " ").replace("-", " ")]))
        score = len(want & have)
        if score > best_score:
            best, best_score = r, score
    return best


def _fallback(records: list[dict], total: int) -> str:
    lines = []
    for r in records[:_SUM_SRC_CAP * 2]:
        bits = [x for x in (r.get("party"), r.get("date"), r.get("amount"),
                            f"due {r['due_date']}" if r.get("due_date") else "") if x]
        lines.append(f"- {r.get('title') or r.get('path')} ({r.get('category', 'other')})"
                     + (f": {', '.join(bits)}" if bits else ""))
    more = f"\n- ...and {total - len(lines)} more" if total > len(lines) else ""
    return "Here is what I have on file:\n" + "\n".join(lines) + more


UNSORTED_NOTE = ("These are still unsorted — say “Sort my documents” to file them "
                 "(it'll be quick, I've already read them).")


def _read_inbox(root: Path, deps, files: list[Path]) -> list[dict]:
    """Extract inbox files in parallel (cached) into manifest-style records. Read-only. Each
    document shows up in the activity feed, like a sort's read."""
    from concurrent.futures import ThreadPoolExecutor
    from rewind.jobs import EXTRACT_WORKERS, _record, _rel, cached_extract
    feed = feed_of(deps)
    op = feed.start("Reading your documents")

    def read(p: Path):
        rel = _rel(root, p)
        feed.step("read", f"Reading {p.name}", rel, op=op)
        info = cached_extract(root, deps, p)
        feed.step("extract", f"Understood {p.name}" if info else f"Couldn't read {p.name}", rel,
                  op=op)
        return info

    try:
        with ThreadPoolExecutor(max_workers=EXTRACT_WORKERS) as pool:
            infos = list(pool.map(read, files))
    except Exception:
        feed.fail("I couldn't read those documents.", op=op)
        raise
    feed.done("Read your documents", op=op)
    out = []
    for p, info in zip(files, infos):
        rel = _rel(root, p)
        rec = _record(rel, info) if info else {"path": rel, "title": p.name, "category": "unreadable",
                                               "text": p.name}
        out.append(dict(rec, unsorted=True))
    return out


def summarise(request: str, root: Path, deps, hold=None) -> dict:
    """Read-only summary of all documents or one named document. No checkpoint, no Pinecone.
    Inbox files are read (cached) and summarised as unsorted. `hold` is an optional context manager
    factory yielding a busy reply (or None) around the inbox extraction."""
    from contextlib import nullcontext
    from rewind.jobs import NO_DOCS_MSG, READ_FAILED, _inbox_files, _rel
    root = Path(root)
    manifest = load_manifest(root)
    records = [dict(r, path=r.get("path") or k) for k, r in manifest.items()]
    inbox = _inbox_files(root)
    if not records and not inbox:
        return {"reply": NO_DOCS_MSG, "kind": "answer"}
    rest = _SUM_LEAD_RE.sub("", request, count=1)
    stubs = [{"path": _rel(root, p)} for p in inbox]
    one = _pick_record(rest, records + stubs)
    if one and one in records:
        inbox = []  # a filed document was named: leave the inbox alone
    elif one:
        inbox = [root / one["path"]]
    unsorted: list[dict] = []
    if inbox:
        with (hold() if hold else nullcontext(None)) as busy:
            if busy:
                return busy
            try:
                unsorted = _read_inbox(root, deps, inbox)
            except RateLimited as e:
                return rate_reply(e)
            except ClaudeLimit as e:
                return {"reply": limit_message(e, readonly=True), "kind": "error"}
            except Exception as e:
                print(f"rewind: summarise read failed: {e!r}", file=sys.stderr, flush=True)
                return {"reply": READ_FAILED, "kind": "error"}
        if one:
            one = unsorted[0]
    if one:
        path = one["path"]
        text = ""
        try:
            if is_text_path(path) and (root / path).is_file() and not one.get("unsorted"):
                text = (root / path).read_text(encoding="utf-8", errors="ignore")[:_SUM_TEXT_CAP]
        except OSError:
            pass
        prompt = (
            "Summarise this document in 3 to 5 short bullet points, using only what is below.\n\n"
            f"Title: {one.get('title', '')}\nParty: {one.get('party', '')}\nCategory: {one.get('category', '')}\n"
            f"Date: {one.get('date', '')}\nAmount: {one.get('amount', '')}\nDue: {one.get('due_date', '')}\n"
            f"Details: {one.get('text', '')}\n\nContents:\n{text}"
        )
        shown, plain = [one], _fallback([one], 1)
    else:
        allrecs = records + unsorted
        shown = allrecs[:_SUM_CAP]
        rows = "\n".join(
            f"- [{r['path']}]{' (unsorted)' if r.get('unsorted') else ''} {r.get('category', 'other')} | "
            f"{r.get('title', '')} | {r.get('party', '')} | "
            f"{r.get('date', '')} | {r.get('amount', '')} | due {r.get('due_date', '') or 'n/a'} | "
            f"{(r.get('text') or '')[:200]}" for r in shown)
        prompt = (
            f"Give a short overview of the user's {len(allrecs)} documents below. Start with a one-line "
            "headline, then bullets grouped by category with totals and the nearest deadlines"
            + (", marking the ones tagged (unsorted) as unsorted" if unsorted else "")
            + f". Use only this list.\n\nDocuments:\n{rows}"
        )
        plain = _fallback(allrecs, len(allrecs))
    sources = [r["path"] for r in shown[:_SUM_SRC_CAP] if not r.get("unsorted")]
    try:
        reply = deps.run_claude(prompt).strip()
    except RateLimited as e:
        return rate_reply(e)
    except ClaudeLimit as e:
        return {"reply": limit_message(e, readonly=True), "kind": "error"}
    except Exception as e:
        print(f"rewind: summarise failed: {e!r}", file=sys.stderr, flush=True)
        reply = plain
    if sources:
        reply += f"\n\nSources: {', '.join(sources)}"
    if unsorted:
        reply += f"\n\n{UNSORTED_NOTE}"
    return {"reply": reply, "kind": "answer"}
