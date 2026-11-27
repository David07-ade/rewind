"""Sort the inbox and remember documents."""
from __future__ import annotations

import re
import hashlib
import json
import shutil
import threading
from dataclasses import asdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from rewind import calendar, history
from rewind.activity import of as feed_of
from rewind.actions import begin, commit, count
from rewind.extract import DocInfo
from rewind.limits import RATE_MSG, ClaudeLimit, RateLimited, limit_message
from rewind.filing import deadline_rows, filed_path, format_amount, write_deadlines
from rewind.state import _write_atomic, load_manifest, save_manifest

EMPTY_MSG = "Your inbox is empty — upload some documents first."
NO_HITS_MSG = "I couldn't find anything about that in your documents."
NO_DOCS_MSG = "You don't have any documents yet \u2014 load the samples or add your own."


def inbox_msg(n: int) -> str:
    return (f"Your {n} document{'s are' if n != 1 else ' is'} still in the inbox, so I haven't read "
            "them yet. Say \u201cSort my documents\u201d and I'll read and file them first, "
            "or say “Summarise my documents” for a quick overview.")
EXTRACT_WORKERS = 12
CACHE_CAP = 500
_cache_lock = threading.Lock()
_shared_lock = threading.Lock()


def _cache_file(root: Path) -> Path:
    return Path(root) / "state" / "extract_cache.json"


def _load_cache(root: Path) -> dict:
    return _load_json(_cache_file(root))


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _shared_get(deps: "Deps", sha: str) -> DocInfo | None:
    """A sample document's extraction from the data-root cache shared by every workspace."""
    path = getattr(deps, "shared_cache", None)
    if path is None or not _is_sample(deps, sha):
        return None
    with _shared_lock:
        hit = _load_json(Path(path)).get(sha)
    if isinstance(hit, dict):
        try:
            return DocInfo(**hit)
        except TypeError:
            return None
    return None


def _shared_put(deps: "Deps", sha: str, info: DocInfo | None) -> None:
    path = getattr(deps, "shared_cache", None)
    if path is None or info is None or not _is_sample(deps, sha):
        return  # only operator-controlled sample files ever go in: nothing crosses visitors
    with _shared_lock:
        cache = _load_json(Path(path))
        cache[sha] = asdict(info)
        while len(cache) > CACHE_CAP:
            del cache[next(iter(cache))]
        try:
            _write_atomic(Path(path), cache)
        except OSError:
            pass


def _is_sample(deps: "Deps", sha: str) -> bool:
    shas = getattr(deps, "sample_shas", None)
    try:
        return bool(shas) and sha in shas()
    except Exception:
        return False


def sample_sha_fn(samples_dir) -> Callable[[], frozenset]:
    """A function giving the content hashes of the files in the samples folder, re-read only when
    the folder's files change."""
    memo: dict = {"sig": None, "shas": frozenset()}
    lock = threading.Lock()

    def shas() -> frozenset:
        d = Path(samples_dir) if samples_dir else None
        try:
            files = sorted(p for p in d.iterdir() if p.is_file() and not p.name.startswith("."))                 if d and d.is_dir() else []
            sig = tuple((p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in files)
        except OSError:
            return frozenset()
        with lock:
            if sig != memo["sig"]:
                try:
                    memo["shas"] = frozenset(history.file_sha(p) for p in files)
                except OSError:
                    return frozenset()
                memo["sig"] = sig
            return memo["shas"]
    return shas


def cached_extract(root: Path, deps: "Deps", path: Path, sha: str | None = None) -> DocInfo | None:
    """deps.extract(path), remembered by the file's content hash in state/extract_cache.json
    (and, for the operator's sample files only, in the cache shared by every workspace).
    Unreadable files (None) are stored too but retried next time, since that may be transient."""
    sha = sha or history.file_sha(path)
    if (shared := _shared_get(deps, sha)) is not None:
        return shared
    with _cache_lock:
        hit = _load_cache(root).get(sha)
    if isinstance(hit, dict):
        try:
            return DocInfo(**hit)
        except TypeError:
            pass
    info = deps.extract(path)
    with _cache_lock:
        cache = _load_cache(root)
        cache.pop(sha, None)  # re-insert last so the oldest entries are the ones dropped
        cache[sha] = asdict(info) if info is not None else None
        while len(cache) > CACHE_CAP:
            del cache[next(iter(cache))]
        try:
            _write_atomic(_cache_file(root), cache)
        except OSError:
            pass  # the cache is only an optimisation
    _shared_put(deps, sha, info)
    return info


class EmptyInbox(Exception):
    def __init__(self):
        super().__init__(EMPTY_MSG)


class JobFailed(Exception):
    pass


@dataclass
class Deps:
    extract: Callable[[Path], DocInfo | None]
    memory: Any
    checkpoint: Callable[[str], str]
    restore: Callable[[str], None]
    run_claude: Callable[[str], str]
    list_checkpoints: Callable[[], list[dict]]
    action_gate: Callable[[], None] | None = None  # raises ActionCapped past the hourly cap
    diff_slot: Any = None  # a semaphore: one line diff at a time (rewind.app.Limits sets it)
    activity: Any = None  # rewind.activity.Activity: the engine's live feed (create_app sets it)
    branch_registry: Path | None = None  # rewind.branches registry, outside the workspace tree
    shared_cache: Path | None = None  # data-root extraction cache for the sample files only
    sample_shas: Callable[[], frozenset] | None = None  # content hashes of the sample files


@dataclass
class JobResult:
    version: str
    moves: list[tuple[str, str]]
    needs_review: list[str]
    deadlines: Path


def _inbox_files(root: Path) -> list[Path]:
    inbox = Path(root) / "inbox"
    if not inbox.is_dir():
        return []
    return sorted(
        (p for p in inbox.iterdir() if p.is_file() and not p.name.startswith(".")),
        key=lambda p: p.name,
    )


def _rel(root: Path, p: Path) -> str:
    return p.relative_to(root).as_posix()


def _record(rel: str, info: DocInfo) -> dict:
    amount = format_amount(info.amount, info.currency)
    parts = [info.title, info.party, info.category, info.date or "", amount,
             info.due_date or "", info.summary]
    rec = {
        "_id": "doc-" + hashlib.sha1(rel.encode("utf-8")).hexdigest()[:16],
        "text": " | ".join(p for p in parts if p),
        "path": rel,
        "category": info.category,
        "title": info.title,
        "party": info.party,
        "amount": amount,
        "date": info.date,
        "due_date": info.due_date,
    }
    rec = {k: v for k, v in rec.items() if v}
    if info.amount is not None:
        rec["amount_value"] = float(info.amount)
    if info.currency:
        rec["currency"] = info.currency
    return rec


def _append_moves(root: Path, moves: list[tuple[str, str]]) -> None:
    """journal/moves.json: every sort's [src_rel, dst_rel] pairs, oldest first."""
    journal = root / "journal" / "moves.json"
    journal.parent.mkdir(parents=True, exist_ok=True)
    old = json.loads(journal.read_text(encoding="utf-8")) if journal.is_file() else []
    journal.write_text(json.dumps(old + [list(m) for m in moves]), encoding="utf-8")


READ_FAILED = "Something went wrong while reading your documents — nothing changed."
NEEDS_REVIEW = "Needs a human look"


@dataclass
class SortPlan:
    """What a sort would do: move items for the proposal, plus what apply needs later."""
    items: list[dict]
    infos: dict[str, DocInfo | None]  # inbox path -> what extraction found (None: unreadable)
    shas: dict[str, str]              # inbox path -> content hash when it was read


def _reserve(dst: Path, taken: set[str]) -> Path:
    """`dst`, or dst-2, dst-3... if another document in this batch already claimed it."""
    out, n = dst, 2
    while out.as_posix().lower() in taken or out.exists():
        out = dst.with_name(f"{dst.stem}-{n}{dst.suffix}")
        n += 1
    taken.add(out.as_posix().lower())
    return out


def _reason(info: DocInfo | None) -> str:
    if info is None:
        return NEEDS_REVIEW
    return " — ".join(x for x in (info.category, info.title) if x) or "Sorted by content"


def plan_sort(root: Path, deps: Deps,
              on_event: Callable[[dict], None] = lambda e: None) -> SortPlan:
    """Read every inbox document (in parallel) and work out where each would be filed.
    Nothing on disk changes, so no checkpoint is needed."""
    root = Path(root)
    files = _inbox_files(root)
    if not files:
        raise EmptyInbox()
    shas = {_rel(root, p): history.file_sha(p) for p in files}

    feed = feed_of(deps)

    def read(p: Path):
        on_event({"doc": p.name, "stage": "reading"})
        feed.step("read", f"Reading {p.name}", _rel(root, p))
        info = cached_extract(root, deps, p, shas[_rel(root, p)])
        feed.step("extract", f"Understood {p.name}" if info else f"Couldn't read {p.name}",
                  _rel(root, p))
        on_event({"doc": p.name, "stage": "done"})
        return info

    try:
        with ThreadPoolExecutor(max_workers=EXTRACT_WORKERS) as pool:
            infos = list(pool.map(read, files))
    except ClaudeLimit as e:
        raise JobFailed(limit_message(e)) from e
    except RateLimited as e:
        raise JobFailed(str(e) or RATE_MSG) from e
    except Exception as e:
        raise JobFailed(READ_FAILED) from e
    items, taken = [], set()
    for n, (src, info) in enumerate(zip(files, infos), 1):
        dst = _reserve(filed_path(root, info, src), taken)
        items.append({"id": f"i{n}", "op": "move", "path": _rel(root, src),
                      "to": _rel(root, dst), "reason": _reason(info)})
    return SortPlan(items, {_rel(root, p): i for p, i in zip(files, infos)}, shas)


def apply_sort(root: Path, deps: Deps, items: list[dict], infos: dict[str, DocInfo | None],
               title: str = "", on_event: Callable[[dict], None] = lambda e: None) -> JobResult:
    """File the (already re-validated) move items: one checkpoint, one organise event, then the
    manifest, Pinecone and the deadline files. Any failure rewinds to the checkpoint."""
    root = Path(root)
    label = f"Sorted {count(len(items), 'document')}"
    version = begin(root, deps, "sort", label)
    feed = feed_of(deps)

    moves: list[tuple[str, str]] = []
    changes: list[history.Change] = []
    needs_review: list[str] = []
    records: list[dict] = []
    try:
        for it in items:
            src, dst = root / it["path"], root / it["to"]
            info = infos.get(it["path"])
            if not dst.parent.is_dir():
                feed.step("folder", f"Created folder {dst.parent.name}",
                          dst.parent.relative_to(root).as_posix())
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            feed.step("move", f"Filed {src.name} in {dst.parent.name}", it["to"])
            moves.append((it["path"], it["to"]))
            sha = history.store_blob(root, dst)
            changes.append(history.Change(it["path"], it["to"], sha, sha))
            if info is None:
                needs_review.append(it["to"])
                on_event({"doc": src.name, "stage": "review", "to": it["to"]})
            else:
                records.append(_record(it["to"], info))
                on_event({"doc": src.name, "stage": "filed", "to": it["to"]})

        manifest = load_manifest(root)
        if records:
            deps.memory.upsert(records)
            feed.step("memory", f"Remembered {len(records)} document{'s' if len(records) != 1 else ''}")
            manifest.update({r["_id"]: r for r in records})
            save_manifest(root, manifest)
        rows = deadline_rows(manifest)
        deadlines = write_deadlines(root, rows)
        calendar.refresh_ics(root, rows)
        feed.step("memory", "Refreshed your deadlines")

        _append_moves(root, moves)
        history.record(root, actor="ai", kind="organise", checkpoint=version, changes=changes,
                       label=label, meta={"proposal_title": title} if title else None)
        commit(root)
        return JobResult(version, moves, needs_review, deadlines)
    except Exception as e:
        # Pinecone is rebuilt from the restored manifest on the next boot.
        deps.restore(version)
        if isinstance(e, ClaudeLimit):
            raise JobFailed(limit_message(e)) from e
        if isinstance(e, RateLimited):
            raise JobFailed(str(e) or RATE_MSG) from e
        raise JobFailed(
            f"Something went wrong while sorting, so I rewound to snapshot {version} — nothing changed."
        ) from e


def run_job(root: Path, deps: Deps,
            on_event: Callable[[dict], None] = lambda e: None) -> JobResult:
    """Sort without review: plan, then apply every item."""
    plan = plan_sort(root, deps, on_event)
    return apply_sort(root, deps, plan.items, plan.infos, on_event=on_event)


_USED_RE = re.compile(r"^[ \t>*`]*USED:(.*?)[ \t`]*$", re.I | re.M)


def _split_used(reply: str) -> tuple[str, list[str]]:
    """Strip the trailing `USED:` line from a reply; return (reply, paths it named)."""
    m = None
    for m in _USED_RE.finditer(reply):
        pass
    if not m:
        return reply, []
    paths = re.findall(r"\[([^\]]+)\]", m.group(1)) or [
        x.strip() for x in m.group(1).split(",") if x.strip()]
    return (reply[:m.start()] + reply[m.end():]).strip(), paths


def answer(question: str, deps: Deps, root: Path) -> str:
    reply, paths = answer_sourced(question, deps, root)
    return f"{reply}\n\nSources: {', '.join(paths)}" if paths else reply


def answer_sourced(question: str, deps: Deps, root: Path) -> tuple[str, list[str]]:
    """(reply, the document paths it relied on)."""
    root = Path(root)
    # Drop stale hits (e.g. records a time jump left behind before the resync ran).
    hits = [h for h in deps.memory.search(question)
            if h.get("path") and (root / h["path"]).exists()]
    if not hits:
        if not load_manifest(root):
            n = len(_inbox_files(root))
            if n:
                return inbox_msg(n), []
        return NO_HITS_MSG, []
    docs = "\n\n".join(f"[{h['path']}]\n{h['text']}" for h in hits)
    prompt = (
        "Answer the question briefly, using only the documents below. "
        "If they don't contain the answer, say so. "
        "Finish with one last line of the form `USED: [path], [path]` naming the "
        "documents you relied on, with each path exactly as in its [path] header.\n\n"
        f"Question: {question}\n\nDocuments:\n{docs}"
    )
    reply = deps.run_claude(prompt).strip()
    reply, used = _split_used(reply)
    known = list(dict.fromkeys(h["path"] for h in hits))
    paths = [p for p in used if p in known] or known[:1]
    return reply, paths
