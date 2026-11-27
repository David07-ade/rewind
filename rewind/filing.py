"""Compute filed locations for documents and write the deadlines table."""
from __future__ import annotations

import re
from pathlib import Path

from rewind.extract import DocInfo

SLUG_MAX = 40


def slugify(text: str | None) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    s = s[:SLUG_MAX].rstrip("-")
    return s or "unknown"


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    n = 2
    while True:
        candidate = path.with_name(f"{stem}-{n}{suffix}")
        if not candidate.exists():
            return candidate
        n += 1


def filed_path(root: Path, info: DocInfo | None, src: Path) -> Path:
    filed = Path(root) / "filed"
    if info is None:
        out = _unique(filed / "Other" / "needs-review" / src.name)
    else:
        date = info.date or "undated"
        name = f"{date}_{slugify(info.party)}_{slugify(info.title)}{src.suffix}"
        out = _unique(filed / info.category / name)
    if not out.resolve().is_relative_to(filed.resolve()):
        raise ValueError(f"refusing to file outside {filed}: {out}")
    return out


def format_amount(amount: float | None, currency: str | None) -> str:
    if amount is None:
        return ""
    return f"{amount:,.2f} {currency or ''}".strip()


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def deadline_rows(manifest: dict[str, dict]) -> list[dict]:
    """Manifest records that have a due date, soonest first."""
    rows = [r for r in manifest.values() if r.get("due_date")]
    return sorted(rows, key=lambda r: (r["due_date"], r.get("path", "")))


def write_deadlines(root: Path, rows: list[dict]) -> Path:
    filed = Path(root) / "filed"
    lines = ["| Due | What | Amount | File |", "| --- | --- | --- | --- |"]
    for r in rows:
        what = f"{r.get('title') or ''} ({r.get('party') or ''})"
        rel = r.get("path", "")
        if rel.startswith("filed/"):
            rel = rel[len("filed/"):]
        lines.append(f"| {_cell(r['due_date'])} | {_cell(what)} | {_cell(r.get('amount') or '')} "
                     f"| {_cell(rel)} |")

    filed.mkdir(parents=True, exist_ok=True)
    out = filed / "deadlines.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out
