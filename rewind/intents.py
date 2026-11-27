"""Route a chat message to what Rewind should do with it."""
from __future__ import annotations

import re

_END = r"\s*[.!?]*\s*$"
UNDO_RE = re.compile(r"^\s*(undo|rewind|undo\s+that|put\s+(it|them|everything)\s+back)" + _END,
                     re.IGNORECASE)
REDO_RE = re.compile(r"^\s*(redo|go\s+forward|redo\s+that)" + _END, re.IGNORECASE)
REVERT_LAST_RE = re.compile(
    r"^\s*(rewind|undo|reverse)\s+(everything\s+|what\s+)?(you|that)\s+(just\s+)?(did|done|changed)\b"
    r"|^\s*undo\s+(your|the)\s+last\s+(change|operation)\b", re.IGNORECASE)
REVERT_ALL_RE = re.compile(
    r"^\s*(please\s+)?(undo|rewind|reverse)\s+(everything|it\s+all|all\s+(of\s+)?(that|those|your\s+changes))\b"
    r"|^\s*i\s+(don['’]t|do\s+not)\s+like\s+(the|these|those|your)\s+changes\b", re.IGNORECASE)
TRAVEL_NL_RE = re.compile(
    r"^\s*(go back|take me back|rewind to|back to before|undo the last)\b"
    r"|\bbefore (you|i)\b.*\b(deleted|sorted|drafted|uploaded|added|made)\b", re.IGNORECASE)
PUT_BACK_RE = re.compile(r"^\s*put\s+(?!(it|them|everything)\s*back\b)(.+?)\s+back\b",
                         re.IGNORECASE)
CHECKPOINT_RE = re.compile(
    r"^\s*(save|create|make|add)\s+(a\s+)?checkpoint\b(?:\s+(called|named))?\s*(?P<name>.*)$",
    re.IGNORECASE | re.DOTALL)
DRAFT_RE = re.compile(r"^\s*(draft|write)\b", re.IGNORECASE)
START_FRESH_RE = re.compile(
    r"^\s*(start fresh|start over|clear (my )?(workspace|everything|all documents))\b",
    re.IGNORECASE)
DELETE_RE = re.compile(
    r"^\s*(delete|remove|get\s+rid\s+of|clean\s+up(?!\s+(the\s+|my\s+)?(file\s*)?names)|trash)\b",
    re.IGNORECASE)
EDIT_RE = re.compile(
    r"^\s*(?:(?:rewrite|edit|shorten|correct|reword|proofread)\b.*\b(?:draft|letter|note|document)\b"
    r"|make\s+(?:it|this|the\s+\w+|my\s+\w+)\s+(?:shorter|longer|clearer|simpler|more\s+\w+"
    r"|less\s+\w+|formal|polite|friendlier)\b"
    r"|(?:rewrite|replace)\b.*\bwith\s+(?:a\s+)?summar)",
    re.IGNORECASE)
SUMMARISE_RE = re.compile(
    r"^\s*(please\s+)?((can|could|would) you\s+)?(summari[sz]e|sum up|give me (a|an) (summary|overview)( of)?)\b",
    re.IGNORECASE)
COMPARE_RE = re.compile(r"^\s*(compare|diff|what(['’]s| is) (the )?difference)\b", re.IGNORECASE)
DUPLICATES_RE = re.compile(
    r"\b(find|show|any|check|look)\b.*\bduplicates?\b|^\s*duplicates?" + _END, re.IGNORECASE)
HISTORY_RE = re.compile(r"what (did|have) you (change|changed|done|do)|\bhistory\b", re.IGNORECASE)
# Write actions need an imperative start, so questions ("what is on my calendar?",
# "what sort of insurance do I have?") fall through to a read-only answer.
_PLEASE = r"^\s*(please\s+)?"
# Polite lead-ins ("can you", "could you please", ...) allowed in front of the imperative verb.
_POLITE = r"((can|could|would|will)\s+you\s+(kindly\s+)?(please\s+)?)?"
CALENDAR_RE = re.compile(
    _PLEASE + _POLITE + r"(make|create|add|build|export|generate|set\s+up)\b"
    r".*(\bcalendar\b|\breminders?\b|\.ics\b)"
    r"|^\s*(make\s+)?(a\s+)?(calendar|reminders?)(\s+please)?" + _END, re.IGNORECASE)
BRIEFING_RE = re.compile(
    r"what\s+needs\s+my\s+attention|\bwhat[’']?s\s+due|\bwhats\s+due|\bbrief\s+me\b|\bbriefing\b",
    re.IGNORECASE)
JOB_RE = re.compile(_PLEASE + _POLITE + r"(sort|organi[sz]e|file)\b", re.IGNORECASE)
# Imperative only, so "is my folder tidy?" or "what did you rename?" stay questions.
ORGANISE_RE = re.compile(
    _PLEASE + _POLITE
    + r"((re)?organi[sz]e|tidy|clean\s+up\s+(the\s+|my\s+)?(file\s*)?names|rename)\b",
    re.IGNORECASE)
# Organising the inbox is a sort; organising "my documents" rearranges what is already filed.
INBOX_RE = re.compile(r"\binbox\b", re.IGNORECASE)
MY_DOCS_RE = re.compile(r"\bmy\s+(documents|docs|files|folders)\b", re.IGNORECASE)


def classify(message: str) -> str:
    """One of: undo, redo, revert_all, revert_last, travel_nl, put_back, checkpoint, start_fresh, delete, draft, organise,
    edit, compare, summarise, duplicates, history, calendar, briefing, job, question."""
    if UNDO_RE.match(message):
        return "undo"
    if REDO_RE.match(message):
        return "redo"
    if REVERT_ALL_RE.match(message):
        return "revert_all"
    if REVERT_LAST_RE.match(message):
        return "revert_last"
    if TRAVEL_NL_RE.search(message):
        return "travel_nl"
    if PUT_BACK_RE.match(message):
        return "put_back"
    if CHECKPOINT_RE.match(message):
        return "checkpoint"
    if START_FRESH_RE.match(message):
        return "start_fresh"
    if DELETE_RE.match(message):
        return "delete"
    if DRAFT_RE.match(message):
        return "draft"
    if ORGANISE_RE.match(message):
        return "job" if INBOX_RE.search(message) else "organise"
    if EDIT_RE.match(message) and not CALENDAR_RE.match(message):
        return "edit"
    if COMPARE_RE.match(message):
        return "compare"
    if SUMMARISE_RE.match(message):
        return "summarise"
    if DUPLICATES_RE.search(message):
        return "duplicates"
    if HISTORY_RE.search(message):
        return "history"
    if CALENDAR_RE.match(message):
        return "calendar"
    if BRIEFING_RE.search(message):
        return "briefing"
    if JOB_RE.match(message):
        return "job"
    return "question"
