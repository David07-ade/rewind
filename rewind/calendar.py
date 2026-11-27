"""Deadline calendar (.ics) and the "what needs my attention" selection."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

SOON_DAYS = 14
ICS_PATH = "filed/deadlines.ics"


def _parse(due: str | None) -> date | None:
    try:
        return date.fromisoformat(due or "")
    except ValueError:
        return None


def dated_rows(rows: list[dict]) -> list[dict]:
    """Rows whose due_date is a real date; the rest can't go on a calendar."""
    return [r for r in rows if _parse(r.get("due_date"))]


def _esc(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\n", "\\n"))


def _fold(line: str) -> list[str]:
    """RFC 5545 folding: at most 75 octets per line, continuation lines start with a space."""
    out: list[str] = []
    cur, size, limit = "", 0, 75
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > limit:
            out.append(cur)
            cur, size, limit = " ", 1, 75
        cur += ch
        size += n
    out.append(cur)
    return out


def build_ics(rows: list[dict], stamp: str) -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Rewind//EN", "CALSCALE:GREGORIAN"]
    for r in dated_rows(rows):
        summary = f"Due: {r.get('title', '')}"
        if r.get("amount"):
            summary += f" — {r['amount']}"
        lines += [
            "BEGIN:VEVENT",
            f"UID:{_esc(r.get('_id', ''))}@rewind",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{r['due_date'].replace('-', '')}",
            f"SUMMARY:{_esc(summary)}",
            f"DESCRIPTION:{_esc(r.get('path', ''))}",
            "BEGIN:VALARM",
            "TRIGGER:-P3D",
            "ACTION:DISPLAY",
            "DESCRIPTION:Reminder",
            "END:VALARM",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "".join(f + "\r\n" for line in lines for f in _fold(line))


def refresh_ics(root: Path, rows: list[dict]) -> None:
    """Rewrite filed/deadlines.ics from `rows` if the user has made one; never create it."""
    ics = Path(root) / ICS_PATH
    if ics.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        ics.write_bytes(build_ics(rows, stamp).encode("utf-8"))


def briefing_items(rows: list[dict], today: date) -> dict:
    overdue, soon = [], []
    horizon = today + timedelta(days=SOON_DAYS)
    for r in rows:
        d = _parse(r.get("due_date"))
        if d is None:
            continue
        if d < today:
            overdue.append(r)
        elif d <= horizon:
            soon.append(r)
    key = lambda r: (r["due_date"], r.get("path", ""))  # noqa: E731
    return {"overdue": sorted(overdue, key=key), "soon": sorted(soon, key=key)}
