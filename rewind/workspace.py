"""Workspace routes: the document library, previews, versions, diffs, the activity log, trash,
applying proposals and reverting single operations.

`register(app, ctx)` adds the routes; app.py only builds the `Ctx`.
"""
from __future__ import annotations

import difflib
import json
import mimetypes
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Callable, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from rewind import branches, extract, history, insights, jobs, proposals
from rewind.limits import RATE_MSG, ClaudeLimit, RateLimited, limit_message
from rewind.state import load_manifest
from rewind.timeline import activity
from rewind.work import (_canonical, _listing, inbox_listing, is_text_path, list_trash, purge_trash,
                         recover, restore_version, start_fresh, trash_paths)

TRASH_ERROR = "I couldn't do that just now — try again in a moment."
SAMPLES_PRESENT = "Your sample documents are already here."
NO_SAMPLES = "No sample documents are available."
SAMPLES_ADDED = "I added {n} to your inbox."
REVERT_ERROR = "I couldn't rewind that just now — try again in a moment."
CONFIRM_FRESH = "Confirm that you want to start fresh — everything moves to the Trash, and you can recover it."
CONFIRM_EMPTY = "Confirm that you want to empty the Trash — you can still rewind the timeline to before this step."

SERVE_ROOTS = ("filed", "trash", "state/blobs")
# The only types ever served inline; everything else is an attachment.
INLINE = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "md": "text/plain; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
}
SAFE_HEADERS = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; frame-ancestors 'self'"}
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_DIFF_BYTES = 1 << 20
MAX_DIFF_LINES = 500  # per side: SequenceMatcher is quadratic on repetitive lines
MAX_DIFF_PRODUCT = 50_000
DIFF_BUSY = "I'm already comparing something — try again in a moment."
# One line diff at a time. The default for every engine; rewind.app.Limits hands it to
# deps.diff_slot, so engines sharing a Limits share it (on purpose: diffs are CPU-bound).
DIFF_SLOT = threading.Semaphore(1)
_diff_slot = DIFF_SLOT  # old name, kept for tests


def _slot(deps):
    return getattr(deps, "diff_slot", None) or DIFF_SLOT


def revert_scope(root: Path, deps, scope: str) -> str:
    """Global Rewind: reverse the AI's latest run ("run") or all of today's AI work ("today")."""
    ids = history.ai_today(root) if scope == "today" else history.ai_run_since_last_you(root)
    return history.revert_group(root, deps, ids)


def diff_lines(a_text: str, b_text: str) -> list[dict] | None:
    """Line diff as [{op: same|add|del, text}], or None when the inputs are too big to compare."""
    old, new = a_text.splitlines(), b_text.splitlines()
    if (len(old) > MAX_DIFF_LINES or len(new) > MAX_DIFF_LINES
            or len(old) * len(new) > MAX_DIFF_PRODUCT):
        return None
    lines = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new,
                                                       autojunk=False).get_opcodes():
        if tag == "equal":
            lines += [{"op": "same", "text": t} for t in old[i1:i2]]
            continue
        lines += [{"op": "del", "text": t} for t in old[i1:i2]]
        lines += [{"op": "add", "text": t} for t in new[j1:j2]]
    return lines


@dataclass
class Ctx:
    root: Path
    deps: object
    lock: object
    busy_locked: Callable[[], dict | None]
    syncing_locked: Callable[[], dict | None]
    run_action: Callable[..., dict]
    make_checkpoint: Callable[[str], dict]
    start_travel: Callable[[Callable], dict]
    apply_proposal: Callable[[str, object], dict] | None = None
    edit: Callable[[str, str], dict] | None = None  # (path, instruction) -> chat-style reply
    propose: Callable[[dict, dict], dict] | None = None  # store a proposal; returns it with a token
    today: Callable[[], date] = date.today
    add_items: Callable[[list, list], object] | None = None  # (items, skipped): one upload action
    samples_dir: Path | None = None
    max_files: int = 20
    max_bytes: int = 10 * 1024 * 1024


class RevertAllIn(BaseModel):
    scope: Literal["run", "today"] = "run"


class RecoverIn(BaseModel):
    trash_path: str


class EmptyIn(BaseModel):
    confirm: bool = False


class StartFreshIn(BaseModel):
    confirm: bool = False


class CheckpointIn(BaseModel):
    name: str = Field("", max_length=4000)


class ApplyIn(BaseModel):
    token: str
    item_ids: list[str] | str = "all"  # "all", or the ids of the items to apply


class RevertIn(BaseModel):
    event_id: str


class EditIn(BaseModel):
    path: str = Field(max_length=512)
    instruction: str = Field(max_length=4000)


class RestoreIn(BaseModel):
    path: str
    sha: str


class CompareIn(BaseModel):
    a: str
    b: str


class TrashProposalIn(BaseModel):
    paths: list[Annotated[str, Field(max_length=512)]] = Field(max_length=proposals.MAX_ITEMS)


PICKED_GONE = "I can't find those documents any more."


def _file_response(target: Path, ext: str) -> FileResponse:
    """Inline only for allow-listed types; anything else (svg, html, ...) is an attachment."""
    mime = INLINE.get(ext.lower())
    if mime:
        headers = {**SAFE_HEADERS, "Content-Disposition": "inline"}
        if mime == "application/pdf":
            # Chrome's PDF viewer will not render a document served under CSP sandbox
            headers["Content-Security-Policy"] = "frame-ancestors 'self'"
        return FileResponse(target, media_type=mime, headers=headers)
    return FileResponse(target, media_type="application/octet-stream", filename=target.name,
                        headers=SAFE_HEADERS)


def _mime(path: str) -> str:
    return (INLINE.get(Path(path).suffix.lstrip(".").lower())
            or mimetypes.guess_type(path)[0] or "application/octet-stream")


def _within(root: Path, rel: str) -> Path | None:
    """The file `rel` names, only if it is a regular file under filed/, trash/ or state/blobs/."""
    if not rel or "\x00" in rel:
        return None
    try:
        target = (root / rel).resolve()
        if not target.is_file():
            return None
        for sub in SERVE_ROOTS:
            if target.is_relative_to((root / sub).resolve()):
                return target
    except (ValueError, OSError, RuntimeError):  # RuntimeError: symlink loop
        pass
    return None


def _blob_path(root: Path, sha: str) -> Path:
    if not SHA_RE.fullmatch(sha):
        raise HTTPException(status_code=404, detail="Not found")
    f = root / "state" / "blobs" / sha
    if not f.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return f


def _as_text(f: Path) -> str:
    if f.stat().st_size > MAX_DIFF_BYTES:
        raise HTTPException(status_code=415, detail="Too big to compare")
    data = f.read_bytes()
    try:
        if b"\x00" in data:
            raise ValueError
        text = data.decode("utf-8")
    except ValueError:
        raise HTTPException(status_code=415, detail="Not a text file")
    return text


def _row(root: Path, rec: dict | None, path: str) -> dict:
    f = root / path
    try:
        st = f.stat()
        size = st.st_size
        updated = datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds")
    except OSError:
        size = updated = None
    rec = rec or {}
    return {
        "id": rec.get("_id"), "path": path, "title": rec.get("title") or Path(path).name,
        "party": rec.get("party"), "category": rec.get("category"), "date": rec.get("date"),
        "due_date": rec.get("due_date"), "amount": rec.get("amount"),
        "currency": rec.get("currency"), "amount_value": rec.get("amount_value"),
        "summary": rec.get("summary"), "size": size, "mime": _mime(path), "updated": updated,
    }


RESTORE_ERROR = "I couldn't restore that just now — try again in a moment."
COMPARE_ERROR = "I couldn't compare those just now — try again in a moment."
COMPARE_NEEDS_TWO = "Which two documents should I compare?"
COMPARE_GONE = "I can't find one of those documents."
MAX_COMPARE_BYTES = 20 << 20
MAX_CHANGES = 30
MAGIC = ((b"%PDF", ".pdf"), (b"\x89PNG", ".png"), (b"\xff\xd8\xff", ".jpg"))


def _sniff_ext(f: Path) -> str:
    try:
        head = f.read_bytes()[:12]
    except OSError:
        return ""
    for magic, ext in MAGIC:
        if head.startswith(magic):
            return ext
    return ".webp" if head[:4] == b"RIFF" and head[8:12] == b"WEBP" else ""


def _resolve_ref(root: Path, ref) -> tuple[Path, str, bool] | None:
    """A compare operand -> (file, label, is_text): a filed path, or "sha:<sha>" for a saved
    version. Anything else is None."""
    if not isinstance(ref, str):
        return None
    if ref.startswith("sha:"):
        sha = ref[4:]
        f = root / "state" / "blobs" / sha
        if not SHA_RE.fullmatch(sha) or not f.is_file():
            return None
        try:
            _as_text(f)
            text = True
        except HTTPException:
            text = False
        return f, "an earlier version", text
    found = _canonical(root, [ref])
    if not found:
        return None
    return root / found[0], found[0], is_text_path(found[0])


def _parse_changes(text: str) -> dict:
    data, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
    summary = data.get("summary")
    if not isinstance(summary, str):
        raise ValueError("no summary")
    changes = []
    for c in data.get("changes") or []:
        if isinstance(c, dict) and isinstance(c.get("field"), str):
            changes.append({k: ("" if c.get(k) is None else str(c.get(k)))[:300]
                            for k in ("field", "before", "after")})
    return {"summary": summary.strip()[:600], "changes": changes[:MAX_CHANGES]}


def compare(root: Path, deps, a, b) -> tuple[int, dict]:
    """Compare two documents (filed paths or sha:<sha>). Read-only: no checkpoint, no event.
    Returns (http status, body). Two text files get a line diff; anything else is read by
    Claude from a private temp folder holding only those two copies."""
    root = Path(root)
    ra, rb = _resolve_ref(root, a), _resolve_ref(root, b)
    if ra is None or rb is None:
        return 404, {"reply": COMPARE_GONE, "kind": "error"}
    (fa, la, ta), (fb, lb, tb) = ra, rb
    if ta and tb:
        try:
            old, new = _as_text(fa), _as_text(fb)
        except HTTPException as e:
            return e.status_code, {"reply": str(e.detail), "kind": "error"}
        slot = _slot(deps)
        if not slot.acquire(blocking=False):
            return 429, {"reply": DIFF_BUSY, "kind": "error"}
        try:
            lines = diff_lines(old, new)
        finally:
            slot.release()
        if lines is None:
            return 415, {"reply": "Too big to compare", "kind": "error"}
        same = all(x["op"] == "same" for x in lines)
        return 200, {"kind": "compare", "mode": "text", "a": la, "b": lb, "lines": lines,
                     "reply": "They're identical." if same else f"Here's what changed between {la} and {lb}."}
    try:
        if max(fa.stat().st_size, fb.stat().st_size) > MAX_COMPARE_BYTES:
            return 413, {"reply": "Those are too big for me to compare.", "kind": "error"}
        ext = lambda f: f.suffix if f.parent.name != "blobs" else _sniff_ext(f)  # noqa: E731
        folder, ca, cb = extract.private_pair(fa, fb, ext(fa), ext(fb))
    except OSError:
        return 500, {"reply": COMPARE_ERROR, "kind": "error"}
    try:
        prompt = (
            f"Read the two documents at {ca} (document A: {la}) and {cb} (document B: {lb}) and "
            "compare them. Reply with JSON only, in the form "
            '{"summary": "one or two sentences", "changes": [{"field": "what differs, e.g. '
            'monthly rent", "before": "value in A", "after": "value in B"}]}. '
            'Use {"summary": "...", "changes": []} if they say the same thing.'
        )
        try:
            out = _parse_changes(deps.run_claude(prompt, read_dir=folder.resolve()))
        except RateLimited:
            return 429, {"reply": RATE_MSG, "kind": "answer"}
        except ClaudeLimit as e:
            return 503, {"reply": limit_message(e, readonly=True), "kind": "error"}
        except Exception as e:  # junk, prose, a failed call
            print(f"rewind: compare failed: {e!r}", file=sys.stderr, flush=True)
            return 502, {"reply": COMPARE_ERROR, "kind": "error"}
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return 200, {"kind": "compare", "mode": "ai", "a": la, "b": lb, "reply": out["summary"],
                 **out}


SEARCH_SYNCING = "I'm getting your workspace ready — ask again in a moment."
ANSWER_ERROR = "I couldn't answer that right now — try again in a moment."
MIN_ANSWER_CHARS = 3
NO_SAMPLES_TO_REMOVE = "There are no sample documents to remove."
SAMPLES_LABEL = "Removed the sample documents"


class AnswerCache:
    """Small per-engine LRU of search answers: 16 entries, 10 minutes, keyed by the normalised
    question and the manifest's mtime/size (so new or changed documents miss)."""
    MAX, TTL = 16, 600.0

    def __init__(self, clock=time.monotonic):
        self.clock, self.items, self.lock = clock, {}, threading.Lock()

    def key(self, root: Path, q: str):
        try:
            st = (Path(root) / "state" / "index.json").stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        return (" ".join(q.lower().split()), sig)

    def get(self, key):
        with self.lock:
            hit = self.items.get(key)
            if hit is None or self.clock() - hit[0] > self.TTL:
                self.items.pop(key, None)
                return None
            self.items[key] = self.items.pop(key)  # most recently used last
            return dict(hit[1])

    def put(self, key, value: dict) -> None:
        with self.lock:
            self.items.pop(key, None)
            self.items[key] = (self.clock(), dict(value))
            while len(self.items) > self.MAX:
                del self.items[next(iter(self.items))]


def _search_answer(root: Path, deps, q: str, cache: AnswerCache | None = None) -> dict | None:
    """{reply, sources, kind: answer|error} for a search box question, or None when the query is
    too short. Claude limits come back as an error reply, never an exception."""
    if len(q.strip()) < MIN_ANSWER_CHARS:
        return None
    key = cache.key(root, q) if cache is not None else None
    if cache is not None and (hit := cache.get(key)) is not None:
        return hit
    try:
        reply, sources = jobs.answer_sourced(q.strip(), deps, root)
        out = {"reply": reply, "sources": sources, "kind": "answer"}
        if cache is not None and sources:  # never cache an empty / no-hits reply
            cache.put(key, out)
        return out
    except RateLimited as e:
        return {"reply": str(e) or RATE_MSG, "sources": [], "kind": "error"}
    except ClaudeLimit as e:
        return {"reply": limit_message(e, readonly=True), "sources": [], "kind": "error"}
    except Exception as e:
        print(f"rewind: search answer failed: {e!r}", file=sys.stderr, flush=True)
        return {"reply": ANSWER_ERROR, "sources": [], "kind": "error"}


def sample_paths(root: Path, samples_dir) -> list[str]:
    """Inbox/filed documents whose content matches a file in the samples folder (same bytes,
    whatever the name or folder)."""
    d = Path(samples_dir) if samples_dir else None
    shas: set[str] = set()
    try:
        for p in (d.iterdir() if d and d.is_dir() else []):
            try:
                if p.is_file() and not p.name.startswith("."):
                    shas.add(history.file_sha(p))
            except OSError:
                pass
    except OSError:
        return []
    if not shas:
        return []
    out = []
    for p in _listing(root) + inbox_listing(root):
        try:
            if history.file_sha(root / p) in shas:
                out.append(p)
        except OSError:
            pass
    return out


def register(app: FastAPI, ctx: Ctx) -> None:
    root = Path(ctx.root)
    answers = AnswerCache()

    @app.get("/documents")
    def documents():
        rows, seen = [], set()
        for rec in load_manifest(root).values():
            path = rec.get("path")
            if path:
                seen.add(path)
                rows.append(_row(root, rec, path))
        filed = root / "filed"
        if filed.is_dir():
            for p in sorted(filed.rglob("*")):
                rel = p.relative_to(root).as_posix()
                if p.is_file() and rel not in seen:
                    rows.append(_row(root, None, rel))
        return rows

    @app.get("/documents/{doc_id}")
    def document(doc_id: str):
        rec = load_manifest(root).get(doc_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Not found")
        return {**{k: v for k, v in rec.items() if k != "text"}, "versions": history.versions(root, rec.get("path", "")),
                "related": [_row(root, r, r["path"]) for r in insights.related(root, doc_id)]}

    @app.get("/search")
    def search(request: Request, q: str = Query("", max_length=500), category: str | None = None, min: float | None = None,
               max: float | None = None, from_: str | None = Query(None, alias="from"),
               to: str | None = None, answer: int = 0):
        if answer and request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
            answer = 0  # a page on another site must not spend our Claude budget
        found = insights.search(root, getattr(ctx.deps, "memory", None), q, category or None,
                                min, max, from_ or None, to or None)
        results = [{**_row(root, rec, rec["path"]), "snippet": snippet, "score": score}
                   for rec, snippet, score in found]
        if not answer:
            return results
        with ctx.lock:
            syncing = ctx.syncing_locked()
        if syncing:  # memory is rebuilding: an answer now would be empty, so say so, uncached
            return {"results": results,
                    "answer": {"reply": SEARCH_SYNCING, "sources": [], "kind": "info"}}
        return {"results": results, "answer": _search_answer(root, ctx.deps, q, answers)}

    @app.get("/overview")
    def get_overview():
        return insights.overview(root, ctx.today())

    @app.get("/duplicates")
    def get_duplicates():
        return [{"reason": g["reason"], "docs": [_row(root, r, r["path"]) for r in g["docs"]]}
                for g in insights.duplicates(root)]

    @app.get("/preview")
    def preview(path: str):
        target = _within(root, path)
        if target is None:
            raise HTTPException(status_code=404, detail="Not found")
        return _file_response(target, target.suffix.lstrip("."))

    @app.get("/blob/{sha}")
    def blob(sha: str, ext: str = ""):
        return _file_response(_blob_path(root, sha), ext)

    @app.get("/diff")
    def diff(a: str, b: str):
        old, new = _as_text(_blob_path(root, a)), _as_text(_blob_path(root, b))
        slot = _slot(ctx.deps)
        if not slot.acquire(blocking=False):
            return JSONResponse({"reply": DIFF_BUSY}, status_code=429)
        try:
            lines = diff_lines(old, new)
        finally:
            slot.release()
        if lines is None:
            raise HTTPException(status_code=415, detail="Too big to compare")
        return {"lines": lines}

    @app.get("/activity")
    def get_activity():
        try:
            audit = activity(ctx.deps.list_checkpoints(), branches.all_branches(root, ctx.deps))
        except Exception as e:
            print(f"rewind: listing checkpoints failed: {e!r}", file=sys.stderr, flush=True)
            audit = []
        return {"events": list(reversed(history.events(root))), "audit": audit}

    @app.get("/trash")
    def get_trash():
        return {"items": list_trash(root)}

    @app.post("/recover")
    def post_recover(body: RecoverIn):
        return ctx.run_action(lambda: recover(root, ctx.deps, body.trash_path),
                              TRASH_ERROR, "recover")

    @app.post("/trash/empty")
    def post_empty(body: EmptyIn):
        if not body.confirm:
            return JSONResponse({"reply": CONFIRM_EMPTY, "kind": "error"}, status_code=400)
        return ctx.run_action(lambda: purge_trash(root, ctx.deps), TRASH_ERROR, "purge",
                              syncing=False)

    @app.post("/start-fresh")
    def post_start_fresh(body: StartFreshIn):
        if not body.confirm:
            return JSONResponse({"reply": CONFIRM_FRESH, "kind": "error"}, status_code=400)
        return ctx.run_action(lambda: start_fresh(root, ctx.deps), TRASH_ERROR, "trash")

    @app.post("/checkpoint")
    def post_checkpoint(body: CheckpointIn):
        return ctx.make_checkpoint(body.name)

    @app.post("/apply")
    def post_apply(body: ApplyIn):
        return ctx.apply_proposal(body.token, body.item_ids)

    @app.post("/revert")
    def post_revert(body: RevertIn):
        return ctx.run_action(lambda: history.revert(root, ctx.deps, body.event_id),
                              REVERT_ERROR, "revert")

    @app.post("/revert-all")
    def post_revert_all(body: RevertAllIn):
        return ctx.run_action(lambda: revert_scope(root, ctx.deps, body.scope),
                              REVERT_ERROR, "revert")

    @app.post("/load-samples")
    def post_load_samples():
        items, skipped = [], []
        d = ctx.samples_dir
        try:
            names = sorted(p for p in d.iterdir()
                           if p.is_file() and not p.name.startswith(".")) if d else []
        except OSError:
            names = []
        have = set()
        for sub in ("inbox", "filed"):
            for f in (root / sub).rglob("*"):
                try:
                    if f.is_file():
                        have.add(history.file_sha(f))
                except OSError:
                    pass
        present = 0
        for p in names:
            try:
                if history.file_sha(p) in have:
                    present += 1
                    continue
            except OSError:
                continue
            if len(items) >= ctx.max_files:
                skipped.append(f"{p.name} (only {ctx.max_files} files at a time)")
                continue
            try:
                if p.stat().st_size > ctx.max_bytes:
                    skipped.append(f"{p.name} (over {ctx.max_bytes // (1024 * 1024)} MB)")
                    continue
                items.append((p.name, p.read_bytes()))
            except OSError:
                continue
        if not items and present:
            return {"reply": SAMPLES_PRESENT, "kind": "info"}
        if not items or ctx.add_items is None:
            return JSONResponse({"reply": NO_SAMPLES, "kind": "error"}, status_code=404)
        out = ctx.add_items(items, skipped)
        if isinstance(out, dict):
            n = len(out["saved"])
            out = {**out, "kind": "upload", "reply": SAMPLES_ADDED.format(
                n=f"{n} sample document{'s' if n != 1 else ''}")}
        return out

    @app.post("/remove-samples")
    def post_remove_samples():
        """Trash only the documents that are copies of the sample files: one reversible action.
        Real uploads are never touched."""
        def go() -> str:
            paths = sample_paths(root, ctx.samples_dir)
            if not paths:
                return NO_SAMPLES_TO_REMOVE
            trash_paths(root, ctx.deps, paths, "you", inbox=True, label=SAMPLES_LABEL)
            n = len(paths)
            return (f"Removed {n} sample document{'s' if n != 1 else ''}. "
                    "You can recover them anytime.")
        out = ctx.run_action(go, TRASH_ERROR, "trash")
        if out.get("reply") == NO_SAMPLES_TO_REMOVE:
            return {"reply": NO_SAMPLES_TO_REMOVE, "kind": "info"}
        return out

    @app.post("/edit")
    def post_edit(body: EditIn):
        rel, why, status = proposals.edit_check(root, body.path)
        if rel is None:
            return JSONResponse({"reply": why, "kind": "error"}, status_code=status)
        if not body.instruction.strip():
            return JSONResponse({"reply": "Tell me what to change.", "kind": "error"},
                                status_code=400)
        if ctx.edit is None:
            return JSONResponse({"reply": "I can't edit documents just now.", "kind": "error"},
                                status_code=503)
        return ctx.edit(rel, body.instruction)

    @app.post("/restore-version")
    def post_restore(body: RestoreIn):
        return ctx.run_action(lambda: restore_version(root, ctx.deps, body.path, body.sha),
                              RESTORE_ERROR, "restore")

    @app.post("/trash-proposal")
    def post_trash_proposal(body: TrashProposalIn):
        """Move to Trash on documents the user picked: exact filed paths, no AI picker.
        Nothing moves until the proposal is approved (POST /apply)."""
        paths = _canonical(root, body.paths)
        if not paths or ctx.propose is None:
            return JSONResponse({"reply": PICKED_GONE, "kind": "error"}, status_code=404)
        proposal, extra = proposals.trash_proposal(
            root, paths, {p: "You chose Move to Trash" for p in paths})
        proposal = ctx.propose({**proposal, "actor": "you"}, extra)
        n = len(paths)
        return {"kind": "proposal", "proposal": proposal,
                "reply": f"Move {'this document' if n == 1 else f'these {n} documents'} to the "
                         "Trash? You can recover them any time."}

    @app.post("/compare")
    def post_compare(body: CompareIn):
        status, out = compare(root, ctx.deps, body.a, body.b)
        return out if status == 200 else JSONResponse(out, status_code=status)
