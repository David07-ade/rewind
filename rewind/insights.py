"""Read-only views over the library: search, overview, duplicates and related documents.

Everything here works on manifest records (state/index.json) and never changes the disk.
Functions return manifest records; workspace.py turns them into API rows.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

from rewind import history
from rewind.state import load_manifest

UPCOMING_DAYS = 30
RECENT_EVENTS = 5
NEAR_DAYS = 3
SNIPPET_CHARS = 160
SEMANTIC_K = 10
SUFFIXES = {"ltd", "limited", "co", "company", "inc", "incorporated", "llc", "corp",
            "corporation", "plc", "the"}
PAYMENT_CATEGORIES = ("receipt", "bill")


def norm_party(party) -> str:
    """Lowercase, no punctuation, no company suffixes: "Acme Homes, Ltd." -> "acme homes"."""
    words = re.sub(r"[^a-z0-9\s]", " ", str(party or "").lower()).split()
    return " ".join(w for w in words if w not in SUFFIXES)


def _parse(d) -> date | None:
    try:
        return date.fromisoformat(str(d)[:10])
    except ValueError:
        return None


def _exists(root: Path, rec: dict) -> bool:
    p = rec.get("path")
    return bool(p) and (root / p).is_file()


def _snippet(text, q: str) -> str:
    text = " ".join(str(text or "").split())
    at = -1
    for tok in q.lower().split():
        at = text.lower().find(tok)
        if at >= 0:
            break
    start = max(0, at - 40) if at > 0 else 0
    out = text[start:start + SNIPPET_CHARS]
    return ("…" if start else "") + out + ("…" if start + SNIPPET_CHARS < len(text) else "")


def _passes(rec: dict, category, lo, hi, d_from, d_to) -> bool:
    if category and str(rec.get("category") or "").lower() != category.lower():
        return False
    if lo is not None or hi is not None:
        v = rec.get("amount_value")
        if not isinstance(v, (int, float)):
            return False
        if (lo is not None and v < lo) or (hi is not None and v > hi):
            return False
    if d_from or d_to:
        d = str(rec.get("date") or "")[:10]
        if not d or (d_from and d < d_from) or (d_to and d > d_to):
            return False
    return True


def search(root: Path, memory, q: str = "", category=None, lo=None, hi=None,
           d_from=None, d_to=None) -> list[tuple[dict, str, float | None]]:
    """[(record, snippet, score)]. With a query: semantic hits (only files that still exist)
    merged with plain text matches from the manifest; with none: just the filters."""
    root = Path(root)
    records = {r["path"]: r for r in load_manifest(root).values()
               if r.get("path") and _exists(root, r)}
    q = (q or "").strip()
    out: dict[str, tuple[dict, str, float | None]] = {}
    if q:
        try:
            hits = memory.search(q, SEMANTIC_K) if memory is not None else []
        except Exception:  # memory down or not configured: the manifest still answers
            hits = []
        for h in hits:
            rec = records.get(h.get("path"))
            if rec is not None:
                out[rec["path"]] = (rec, _snippet(h.get("text") or rec.get("text"), q),
                                    h.get("score"))
        toks = q.lower().split()
        for path, rec in records.items():
            if path in out:
                continue
            hay = " ".join(str(rec.get(k) or "") for k in
                           ("title", "party", "category", "summary", "text")).lower()
            if all(t in hay for t in toks):
                out[path] = (rec, _snippet(rec.get("summary") or rec.get("text"), q), 0.0)
    else:
        for path, rec in records.items():
            out[path] = (rec, _snippet(rec.get("summary"), ""), None)
    rows = [v for v in out.values() if _passes(v[0], category, lo, hi, d_from, d_to)]
    rows.sort(key=lambda v: (-(v[2] or 0), str(v[0].get("title") or "")))
    return rows


def overview(root: Path, today: date) -> dict:
    root = Path(root)
    recs = [r for r in load_manifest(root).values() if _exists(root, r)]
    by_cat: dict[str, int] = {}
    sums: dict[tuple[str, str], float] = {}
    upcoming = []
    for r in recs:
        cat = r.get("category") or "other"
        by_cat[cat] = by_cat.get(cat, 0) + 1
        v = r.get("amount_value")
        if isinstance(v, (int, float)):
            key = (cat, r.get("currency") or "")
            sums[key] = sums.get(key, 0.0) + v
        due = _parse(r.get("due_date"))
        if due is not None and (due - today).days <= UPCOMING_DAYS:
            upcoming.append({"title": r.get("title") or Path(r["path"]).name,
                             "due_date": due.isoformat(), "days_left": (due - today).days,
                             "amount": r.get("amount"), "path": r["path"]})
    upcoming.sort(key=lambda u: (u["due_date"], u["title"]))
    return {
        "counts": {"documents": len(recs), "by_category": dict(sorted(by_cat.items()))},
        "totals": [{"category": c, "currency": cur, "total": round(t, 2)}
                   for (c, cur), t in sorted(sums.items())],
        "upcoming": upcoming,
        "recent": list(reversed(history.events(root)))[:RECENT_EVENTS],
    }


def _first_seen(root: Path) -> dict[str, str]:
    seen: dict[str, str] = {}
    for e in history.events(root):  # oldest first
        for c in e.get("changes", []):
            after = c.get("after")
            if after and after not in seen:
                seen[after] = str(e.get("time") or "")
    return seen


def duplicates(root: Path) -> list[dict]:
    """[{reason: "exact"|"near", docs: [record, ...]}], each group oldest first.
    Exact: same file contents. Near: same party and amount, dates within 3 days."""
    root = Path(root)
    seen = _first_seen(root)
    recs = [r for r in load_manifest(root).values() if _exists(root, r)]

    def age(r):
        return (str(r.get("date") or "9999")[:10], seen.get(r["path"], "9999"), r["path"])

    recs.sort(key=age)
    by_sha: dict[str, list[dict]] = {}
    for r in recs:
        try:
            by_sha.setdefault(history.file_sha(root / r["path"]), []).append(r)
        except OSError:
            continue
    groups = [{"reason": "exact", "docs": g} for g in by_sha.values() if len(g) > 1]
    firsts = [g[0] for g in by_sha.values()]  # one stand-in per distinct file
    buckets: dict[tuple, list[dict]] = {}
    for r in firsts:
        v, party, d = r.get("amount_value"), norm_party(r.get("party")), _parse(r.get("date"))
        if party and isinstance(v, (int, float)) and d is not None:
            buckets.setdefault((party, round(float(v), 2), r.get("category")), []).append(r)
    for bucket in buckets.values():
        bucket.sort(key=lambda r: _parse(r["date"]))
        run = [bucket[0]]
        for r in bucket[1:] + [None]:
            if r is not None and _parse(r["date"]) - _parse(run[-1]["date"]) <= timedelta(NEAR_DAYS):
                run.append(r)
                continue
            if len(run) > 1:
                groups.append({"reason": "near", "docs": sorted(run, key=age)})
            run = [r] if r is not None else []
    return groups


def trash_candidates(groups: list[dict]) -> list[str]:
    """Paths to trash: everything but the oldest document in each group."""
    keep = {g["docs"][0]["path"] for g in groups}
    out: list[str] = []
    for g in groups:
        for r in g["docs"][1:]:
            if r["path"] not in keep and r["path"] not in out:
                out.append(r["path"])
    return out


def related(root: Path, doc_id: str) -> list[dict]:
    root = Path(root)
    manifest = load_manifest(root)
    me = manifest.get(doc_id)
    if me is None:
        return []
    party = norm_party(me.get("party"))
    cat, val = str(me.get("category") or "").lower(), me.get("amount_value")
    pays = cat.startswith(PAYMENT_CATEGORIES) and isinstance(val, (int, float))
    out = []
    for r in manifest.values():
        if r.get("_id") == doc_id or not _exists(root, r):
            continue
        same_party = bool(party) and norm_party(r.get("party")) == party
        rc = str(r.get("category") or "").lower()
        same_amount = (pays and rc.startswith(PAYMENT_CATEGORIES)
                       and r.get("amount_value") == val)
        if same_party or same_amount:
            out.append(r)
    return out
