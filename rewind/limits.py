"""Shared rate-limit signals: our own hourly cap (RateLimited) and Claude's usage limit."""
from __future__ import annotations

import re
from contextvars import ContextVar

RATE_MSG = "I've done a lot of thinking this hour — give me a few minutes."
WS_RATE_MSG = "You've used your share of thinking for this hour — try again a bit later."


ACTION_CAP_MSG = "I've made a lot of changes this hour — give me a few minutes."
BUSY_CLAUDE_MSG = "I'm busy thinking about other requests — try again in a moment."


class RateLimited(Exception):
    pass


class ActionCapped(RateLimited):
    """Too many checkpoint-creating actions this hour (the public link's global cap)."""


DISK_FULL_MSG = ("Your workspace has reached its storage limit. Open Rewind in a private window "
                 "to start a new workspace, or sign in to an account with space.")

# Actions that shrink the live data (Trash, empty the Trash, remove samples, start fresh) must
# still work when the workspace is over its disk budget. begin() sets this around the gate call.
BUDGET_EXEMPT_KINDS = frozenset({"trash", "purge"})
budget_exempt: ContextVar[bool] = ContextVar("rewind_budget_exempt", default=False)


class WorkspaceFull(ActionCapped):
    """This workspace used its disk budget (documents + history + snapshots)."""


def rate_reply(e: RateLimited) -> dict:
    """The chat reply for a RateLimited: the hourly-thinking and busy notices are answers, the
    action cap is an error (nothing was changed)."""
    if isinstance(e, WorkspaceFull):
        return {"reply": str(e) or DISK_FULL_MSG, "kind": "error"}
    if isinstance(e, ActionCapped):
        return {"reply": ACTION_CAP_MSG, "kind": "error"}
    return {"reply": str(e) or RATE_MSG, "kind": "answer"}


class ClaudeLimit(RuntimeError):
    """Claude's own usage/rate limit (e.g. "You've hit your 5-hour limit · resets 7:10pm")."""


_LIMIT_RE = re.compile(r"hit your|usage limit|rate limit|limit[^\n]{0,60}resets", re.I)
# Stricter, for non-JSON process output where "resets" may be e.g. "connection resets".
_STRICT_RE = re.compile(r"hit your[^\n]*limit|usage limit|rate limit", re.I)
# Just the time phrase: up to the first . , ; or newline, plus one optional "(...)" right after.
_RESET_RE = re.compile(r"resets\s+([^.,;\n(]*[^.,;\n(\s](?:[ \t]*\([^)\n]*\))?)", re.I)

LIMIT_MSG = "Claude's usage limit is reached, so I didn't change anything."
LIMIT_READ_MSG = "Claude's usage limit is reached — try again later."


def is_limit_text(text: str | None, strict: bool = False) -> bool:
    return bool(text and (_STRICT_RE if strict else _LIMIT_RE).search(text))


def limit_message(exc: BaseException, readonly: bool = False) -> str:
    """The friendly reply for a ClaudeLimit, with the reset time when the text has one."""
    m = _RESET_RE.search(str(exc))
    when = m.group(1).strip() if m else None
    base = LIMIT_READ_MSG if readonly else LIMIT_MSG
    return f"{base} It resets {when}." if when else base
