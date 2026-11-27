"""Rewind web app: upload, chat, file tree, timeline."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import sys
import contextlib
import threading
import time
import uuid
from datetime import date, datetime, timezone
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Callable

from collections import deque

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from rewind import actions, branches, calendar, history, insights, proposals
from rewind.work import _listing as _filed_listing
from rewind.activity import Activity
from rewind.intents import CHECKPOINT_RE, JOB_RE, MY_DOCS_RE, classify
from rewind.filing import deadline_rows
from rewind.limits import (ACTION_CAP_MSG, WS_RATE_MSG, BUSY_CLAUDE_MSG, RATE_MSG, ActionCapped, ClaudeLimit,
                           RateLimited, limit_message, rate_reply)
from rewind.jobs import EXTRACT_WORKERS, Deps, EmptyInbox, JobFailed, answer, plan_sort
from rewind.work import NOT_IN_TRASH, NOTHING_TO_CLEAR, PROTECTED
from rewind.state import ResyncGuard, Superseded, load_manifest, read_pos, resync
from rewind.work import draft, pick_paths, put_back, save_checkpoint, summarise
from rewind.workspace import (revert_scope, COMPARE_NEEDS_TWO, DIFF_SLOT, REVERT_ERROR, TRASH_ERROR, Ctx,
                              compare, register)

STATIC = Path(__file__).parent / "static"
MAX_WORKSPACE_FILES = 60  # inbox + filed + trash
MAX_WORKSPACE_BYTES = 100 * 1024 * 1024
WORKSPACE_FULL = "Your workspace is full — move some documents to the Trash and empty it."
JOB_STARTED = "Reading your documents — this takes a few seconds."
BUSY = "I'm still sorting — give me a moment."
BUSY_TRAVEL = "I'm still time-travelling — give me a moment."
BUSY_ACTION = "I'm in the middle of something — give me a moment."
NO_DEADLINES = "No deadlines yet — sort some documents first."
NOTHING_URGENT = "Nothing urgent — no deadlines in the next 14 days."
CALENDAR_ERROR = "I couldn't make the calendar just now — try again in a moment."
BRIEFING_ERROR = "I couldn't read your deadlines just now — try again in a moment."
EDIT_ERROR = "I couldn't edit that just now — try again in a moment."
NO_DUPLICATES = "I didn't find any duplicates — everything looks different to me."
DUPLICATES_ERROR = "I couldn't look for duplicates just now — try again in a moment."
NO_PICK = "I couldn't tell which documents you mean — try naming them."
DRAFT_ERROR = "I couldn't write that just now — try again in a moment."
PUT_BACK_ERROR = "I couldn't put those back just now — try again in a moment."
OFFER_ERROR = "I couldn't work out where you mean just now — try again in a moment."
APPLY_ERROR = "I couldn't make those changes just now — try again in a moment."
ORGANISE_ERROR = "I couldn't work out how to tidy up just now — try again in a moment."
START_FRESH_ASK = ("Start fresh? Every document in your inbox and library moves to the Trash, "
                   "and you can recover them anytime. Confirm to go ahead.")
ICS_PATH = calendar.ICS_PATH
BUSY_UPLOAD = "I'm still saving your last upload — give me a moment."
TRAVEL_ERROR = "I couldn't time-travel just now — try again in a moment."
UPLOAD_ERROR = "I couldn't add those files just now — try again in a moment."
SYNCING = "I'm getting your workspace ready — ask again in a moment."
ACTION_LABELS = {"revert": "Rewinding", "recover": "Recovering a document",
                 "trash": "Moving documents to the Trash", "restore": "Restoring an earlier version",
                 "purge": "Emptying the Trash", "checkpoint": "Saving a checkpoint"}
NO_MOVE_REPLIES = {actions.TIMELINE_ERROR, actions.NOTHING_MSG, actions.NOTHING_REDO,
                   actions.STALE_POINT, actions.NOT_ON_TIMELINE, actions.ALREADY_THERE,
                   actions.NO_POINT, branches.NO_BRANCH, branches.ALREADY_ON,
                   branches.EMPTY_BRANCH}
ANSWER_ERROR = "I couldn't answer that right now — try again in a moment."
NOT_SIGNED_IN = "Claude couldn't read any documents — is Claude Code signed in on the Sprite?"


RATE_LIMIT = 60
WS_RATE_LIMIT = 40  # one workspace's share of those, so one visitor cannot spend them all
ACTION_LIMIT = 120  # checkpoint-creating actions per rolling hour, all visitors together
CLAUDE_SLOTS = 4  # non-extraction Claude calls in flight at once
EXTRACT_WAIT = 300.0  # seconds a sort worker waits for an extraction slot
MAX_JSON_BODY = 1024 * 1024
RATE_WINDOW = 3600.0
LOCKED = "Locked — enter the passcode."
COOKIE = "rw_pass"
MAX_FILES = 20
DEFAULT_SAMPLES = "/home/sprite/samples"
MAX_BYTES = 10 * 1024 * 1024
OPEN_PATHS = {"/health", "/login"}
LOGIN_TRIES = 5
LOGIN_WINDOW = 60.0
TOO_MANY = "Too many tries — wait a minute."
MAX_BODY = MAX_FILES * MAX_BYTES + 1024 * 1024
TOO_BIG_JSON = "That message is too long."
TOO_BIG = "That's too much to upload at once — try fewer or smaller files."
LOGIN_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Rewind</title>
<body style="font-family:system-ui,sans-serif;max-width:22rem;margin:20vh auto;padding:0 1rem">
<h1>Rewind</h1><p>{note}</p>
<form method="post" action="/login"><input type="password" name="passcode" placeholder="Passcode" autofocus required>
<button type="submit">Enter</button></form></body>"""

SENTINELS = {NOT_IN_TRASH, NOTHING_TO_CLEAR, history.NO_EVENT, history.ALREADY, history.ALL_CHANGED,
             history.NOTHING, history.NO_AI}


class ChatIn(BaseModel):
    message: str = Field(max_length=4000)


class TravelIn(BaseModel):
    pos: int
    id: str | None = None  # the checkpoint id the user was shown; refused if it changed


def _sort_offer(plan) -> str:
    n = len(plan.items)
    unread = sum(1 for i in plan.infos.values() if i is None)
    reply = (f"I've read {actions.count(n, 'document')} — here's where I'd file "
             f"{'it' if n == 1 else 'them'}. Approve all, or review them first.")
    if unread:
        reply += (f" I couldn't read {unread}, so I'd put "
                  f"{'it' if unread == 1 else 'them'} in Other/needs-review.")
    return reply


class _Static(StaticFiles):
    """app.js / app.css, revalidated on every load so a deploy is never half-cached."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def _label(k: int) -> str:
    return f"Added {actions.count(k, 'document')}"


def _fallback_briefing(items: dict) -> str:
    def bullet(r: dict) -> str:
        amount = f" — {r['amount']}" if r.get("amount") else ""
        return f"- {r['due_date']}: {r.get('title', r.get('path', ''))}{amount}"

    parts = []
    if items["overdue"]:
        parts.append("Overdue:\n" + "\n".join(bullet(r) for r in items["overdue"]))
    if items["soon"]:
        parts.append("Due in the next 14 days:\n" + "\n".join(bullet(r) for r in items["soon"]))
    return "\n\n".join(parts)


def _unique(inbox: Path, name: str) -> Path:
    dst = inbox / name
    n = 2
    while dst.exists():
        p = Path(name)
        dst = inbox / f"{p.stem}-{n}{p.suffix}"
        n += 1
    return dst


def _tree(base: Path) -> list[str]:
    if not base.is_dir():
        return []
    return sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file())


def passcode_token(passcode: str | None) -> str | None:
    """The passcode cookie's value (an HMAC of the passcode), or None when there is no gate."""
    return hmac.new(passcode.encode(), b"rewind", hashlib.sha256).hexdigest() if passcode else None


def client_ip(request: Request) -> str:
    """Fly's proxy sets Fly-Client-IP (a client can't spoof it through the proxy); failing
    that, the last X-Forwarded-For entry is the one the nearest proxy appended."""
    fly = request.headers.get("fly-client-ip", "").strip()
    if fly:
        return fly
    fwd = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
    return fwd or (request.client.host if request.client else "?")


def client_key(request: Request) -> str:
    """The throttling key for a client: the full IPv4 address, or the /64 for IPv6 (one
    household or VM usually owns a whole /64)."""
    ip = client_ip(request)
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


class LoginThrottle:
    """At most LOGIN_TRIES failures per client IP per LOGIN_WINDOW seconds."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.failures: dict[str, deque[float]] = {}  # client ip -> recent failed login times
        self.lock = threading.Lock()

    def blocked(self, ip: str) -> bool:
        now = self.clock()
        with self.lock:
            for key in list(self.failures):  # forget expired tries, and IPs with none left
                q = self.failures[key]
                while q and q[0] <= now - LOGIN_WINDOW:
                    q.popleft()
                if not q:
                    del self.failures[key]
            return len(self.failures.get(ip, ())) >= LOGIN_TRIES

    def fail(self, ip: str) -> None:
        with self.lock:
            self.failures.setdefault(ip, deque()).append(self.clock())


def make_gate(token: str | None, open_paths=OPEN_PATHS):
    """The body-cap + passcode middleware (for app.middleware("http"))."""
    async def gate_mw(request: Request, call_next):
        try:
            too_big = int(request.headers.get("content-length", 0)) > MAX_BODY
        except ValueError:
            too_big = False
        if request.method == "POST" and request.url.path == "/upload" and too_big:
            return JSONResponse({"reply": TOO_BIG, "kind": "error"}, status_code=413)
        if request.method == "POST" and request.url.path != "/upload":
            try:
                big_json = int(request.headers.get("content-length", 0)) > MAX_JSON_BODY
            except ValueError:
                big_json = False
            if big_json:
                return JSONResponse({"reply": TOO_BIG_JSON, "kind": "error"}, status_code=413)
        if token is None or request.url.path in open_paths:
            return await call_next(request)
        if hmac.compare_digest(request.cookies.get(COOKIE, "").encode(), token.encode()):
            return await call_next(request)
        if request.method == "GET" and request.url.path == "/":
            return RedirectResponse("/login", status_code=303)
        return JSONResponse({"reply": LOCKED}, status_code=401)

    return gate_mw


def add_login_routes(app: FastAPI, token: str | None, throttle: LoginThrottle) -> None:
    """GET/POST /login: the passcode page, throttled per client IP."""
    @app.get("/login")
    def login_page():
        return HTMLResponse(LOGIN_PAGE.format(note="Enter the passcode to continue."))

    @app.post("/login")
    def login(request: Request, attempt: str = Form("", alias="passcode")):
        ip = client_key(request)
        if throttle.blocked(ip):
            return HTMLResponse(LOGIN_PAGE.format(note=TOO_MANY), status_code=429)
        good = token is None or hmac.compare_digest(
            hmac.new(attempt.encode(), b"rewind", hashlib.sha256).hexdigest().encode(),
            token.encode())
        if not good:
            throttle.fail(ip)
            return HTMLResponse(LOGIN_PAGE.format(note="Wrong passcode."), status_code=401)
        r = RedirectResponse("/", status_code=303)
        if token:
            r.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=True)
        return r



class Limits:
    """The rate limits one engine instance enforces. Build one and pass it to several
    create_app(..., limits=shared) calls to make them share a single budget: the hourly Claude
    calls, the in-flight Claude slots, the extraction pool and the hourly action cap."""

    def __init__(self, clock=time.time, ws_limit: int = WS_RATE_LIMIT):
        self.clock = clock
        self.ws_limit = ws_limit
        self.lock = threading.Lock()
        self.calls: deque[float] = deque()
        self.ws_calls: dict[str, deque[float]] = {}  # per workspace: survives engine recycles
        self.actions: deque[float] = deque()
        self.slots = threading.BoundedSemaphore(CLAUDE_SLOTS)
        self.extract_slots = threading.BoundedSemaphore(EXTRACT_WORKERS)
        # Line diffs (compare, /diff) run one at a time across every engine sharing these
        # limits — by default the whole process, on purpose: a diff is CPU-bound.
        self.diff_slot = DIFF_SLOT

    def action_gate(self) -> None:
        """At most ACTION_LIMIT checkpoint-creating actions per rolling hour (every action
        passes actions.begin)."""
        now = self.clock()
        with self.lock:
            while self.actions and self.actions[0] <= now - RATE_WINDOW:
                self.actions.popleft()
            if len(self.actions) >= ACTION_LIMIT:
                raise ActionCapped(ACTION_CAP_MSG)
            self.actions.append(now)

    def limited(self, fn, sem, wait=None, ws_key=None):
        """wait=None: refuse at once when full; else block up to `wait` seconds for a slot.
        ws_key: also spend that workspace's own hourly share (ws_limit calls)."""
        def wrapper(*a, **kw):
            if not (sem.acquire(blocking=False) if wait is None else sem.acquire(timeout=wait)):
                raise RateLimited(BUSY_CLAUDE_MSG)
            try:
                now = self.clock()
                with self.lock:  # only a call that got a slot spends hourly budget
                    while self.calls and self.calls[0] <= now - RATE_WINDOW:
                        self.calls.popleft()
                    mine = self.ws_calls.setdefault(ws_key, deque()) if ws_key else None
                    if mine is not None:
                        while mine and mine[0] <= now - RATE_WINDOW:
                            mine.popleft()
                        if len(mine) >= self.ws_limit:
                            raise RateLimited(WS_RATE_MSG)
                    if len(self.calls) >= RATE_LIMIT:
                        raise RateLimited(RATE_MSG)
                    self.calls.append(now)
                    if mine is not None:
                        mine.append(now)
                return fn(*a, **kw)
            finally:
                sem.release()
        return wrapper

    def apply(self, deps, ws_key=None) -> None:
        """Wrap `deps` in place: callers may tweak other fields later."""
        deps.action_gate = self.action_gate
        deps.diff_slot = self.diff_slot
        deps.run_claude = self.limited(deps.run_claude, self.slots, ws_key=ws_key)
        deps.extract = self.limited(deps.extract, self.extract_slots, EXTRACT_WAIT, ws_key=ws_key)


NEEDS_FILED = {"organise", "duplicates"}


def empty_workspace_reply(inbox_count: int) -> str:
    """Honest reply when a request needs filed documents and there are none yet."""
    if inbox_count:
        return (f"Your {inbox_count} document{'s are' if inbox_count != 1 else ' is'} still in the inbox, "
                "so there's nothing filed for me to work on yet. Say “Sort my documents” and "
                "I'll read and file them first.")
    return ("Your workspace is empty — click “Load sample documents” or add your own, "
            "and I'll get to work.")


def create_app(root: Path, deps: Deps, restore_delay: float = 1.0,
               rollback_delay: float = 3.0, sync_on_start: bool = True,
               today=date.today, passcode: str | None = None,
               clock=time.time, samples_dir: Path | str | None = None,
               limits: Limits | None = None, gate: bool = True,
               on_restored: Callable[[], None] | None = None,
               max_workspace_files: int = MAX_WORKSPACE_FILES,
               max_workspace_bytes: int = MAX_WORKSPACE_BYTES,
               resync_guard: ResyncGuard | None = None,
               ws_key: str | None = None) -> FastAPI:
    """restore_delay: a time jump's reply reaches the browser before the Sprite restarts.
    rollback_delay: a failed job's "rolled back" status stays visible for a poll or two.
    limits: shared rate limits (default: a fresh set on `clock`).
    gate: False skips the passcode / body-cap middleware (an outer app does it).
    on_restored: called after deps.restore succeeds, so an outer layer can recycle the instance."""
    root = Path(root)
    memory_state = {"value": "syncing" if sync_on_start else "ready"}

    guard = resync_guard or ResyncGuard()
    sync_gen = {"v": guard.next() if sync_on_start else 0}  # this engine's place in line

    def boot_sync() -> None:
        gen = sync_gen["v"]
        try:
            with guard.lock:  # one resync per workspace at a time
                resync(root, deps.memory, alive=lambda: guard.current(gen))
            value = "ready"
        except Superseded:
            value = "ready"  # a newer engine owns this workspace's memory now; this one is on its way out
        except Exception as e:
            print(f"rewind: boot resync failed: {e!r}", file=sys.stderr, flush=True)
            value = "error"
        with lock:
            memory_state["value"] = value

    @asynccontextmanager
    async def lifespan(_app):
        if sync_on_start:
            threading.Thread(target=boot_sync, daemon=True).start()
        yield

    app = FastAPI(title="Rewind", lifespan=lifespan)
    app.state.memory_state = memory_state
    inner_restore = deps.restore

    limits = limits or Limits(clock)
    limits.apply(deps, ws_key)
    if deps.activity is None:
        deps.activity = Activity(time.time_ns() // 1000)
    feed = deps.activity  # this engine's live activity feed (shown in /status)
    boot_id = uuid.uuid4().hex  # this instance's own id; the UI reloads after a time jump once it changes
    app.state.boot_id = boot_id
    app.state.limits = limits

    token = passcode_token(passcode)
    throttle = LoginThrottle(clock)
    app.state.login_failures = throttle.failures

    if gate:
        app.middleware("http")(make_gate(token))

    lock = threading.Lock()
    state = {"state": "idle", "reply": None}
    events: list[dict] = []
    rollback_pending = {"value": False}  # a failed job's restore is scheduled but has not fired
    uploading = {"value": False}  # kept out of `state` so /status is unchanged
    summarising = {"value": False}  # an inline inbox read for a summary; sorts wait
    acting = {"value": False}     # a short in-request action (calendar, draft, delete)
    store = proposals.Store()  # proposals waiting for approval (TTL proposals.TTL)
    sort_token = {"value": None}  # the sort proposal /status shows while state is "proposal"

    def busy_locked() -> dict | None:
        """The busy reply if an action is under way. Call with `lock` held."""
        if state["state"] == "running":
            return {"reply": BUSY, "kind": "busy"}
        if state["state"] == "travelling" or rollback_pending["value"]:
            return {"reply": BUSY_TRAVEL, "kind": "busy"}
        if uploading["value"]:
            return {"reply": BUSY_UPLOAD, "kind": "busy"}
        if acting["value"] or summarising["value"]:
            return {"reply": BUSY_ACTION, "kind": "busy"}
        return None

    @contextlib.contextmanager
    def summary_hold():
        """Yield a busy reply, or None after flagging `summarising` for the block's duration."""
        with lock:
            busy = busy_locked() or (
                {"reply": BUSY, "kind": "busy"} if state["state"] == "proposal" else None)
            if not busy:
                summarising["value"] = True
        try:
            yield busy
        finally:
            if not busy:
                with lock:
                    summarising["value"] = False

    def is_busy() -> bool:
        """True while this engine must not be dropped: an action, a sort, a time jump, a
        scheduled rollback, the boot resync or a pending proposal."""
        with lock:
            if busy_locked() or state["state"] == "proposal":
                return True
            if memory_state["value"] == "syncing":
                return True
        return store.pending() > 0

    app.state.is_busy = is_busy

    def syncing_locked() -> dict | None:
        """The syncing reply while the boot resync rebuilds Pinecone. Call with `lock` held.
        Sorts, deletes and put-backs write to Pinecone, so they wait for it."""
        if memory_state["value"] == "syncing":
            return {"reply": SYNCING, "kind": "syncing"}
        return None

    def restore_now(version: str, op: int | None = None,
                    on_fail: Callable[[], None] | None = None) -> None:
        """op: the travel operation that owns the feed; a failed sort's rollback passes none and
        leaves the feed alone."""
        with lock:
            rollback_pending["value"] = False
        if op is not None:
            feed.step("restore", f"Restoring snapshot {version}", op=op)
        try:
            inner_restore(version)  # on a Sprite this restarts the whole machine
        except Exception as e:
            print(f"rewind: restore {version} failed: {e!r}", file=sys.stderr, flush=True)
            if op is not None:
                feed.fail("I couldn't rewind that.", op=op)
            if on_fail is not None:
                try:
                    on_fail()
                except Exception as e2:
                    print(f"rewind: undoing a failed restore failed: {e2!r}", file=sys.stderr,
                          flush=True)
            with lock:
                state["state"], state["reply"] = "error", f"I couldn't rewind to {version}: {e}"
            return
        try:  # the restored disk may carry an older state/branch.json
            branches.sync_mirror(root, deps)
        except Exception as e:
            print(f"rewind: branch mirror sync failed: {e!r}", file=sys.stderr, flush=True)
        if op is not None:
            feed.step("memory", "Rebuilding memory", op=op)
            feed.done("Restored", op=op)
        if on_restored is not None:
            try:
                on_restored()
            except Exception as e:  # the restore itself worked: don't report it as failed
                print(f"rewind: after-restore hook failed: {e!r}", file=sys.stderr, flush=True)
                with lock:
                    if state["state"] == "travelling":
                        state["state"], state["reply"] = "idle", None

    def restore_later(version: str, delay: float, op: int | None = None,
                      on_fail: Callable[[], None] | None = None) -> None:
        t = threading.Timer(delay, restore_now, args=(version, op, on_fail))
        t.daemon = True
        t.start()

    def start_travel(go) -> dict:
        """Run `go(deps)` (travel/undo/redo) under the "travelling" state."""
        with lock:
            busy = busy_locked()
            if busy:
                return busy
            before = dict(state)
            state["state"], state["reply"] = "travelling", None
        op = feed.start("Travelling in time")
        feed.step("checkpoint", "Saving where you are", op=op)
        moved: list[str] = []
        try:  # a branch switch commits the new current branch before the deferred restore
            prev_branch = branches.current(root, deps)
        except Exception:
            prev_branch = None

        def back_to_prev_branch() -> None:
            if prev_branch is not None:
                branches.set_current(root, deps, prev_branch)

        def restore(version: str) -> None:
            moved.append(version)
            restore_later(version, restore_delay, op, back_to_prev_branch)

        try:
            reply = go(replace(deps, restore=restore))
        except Exception as e:  # e.g. the mark checkpoint failed: nothing moved
            print(f"rewind: travel failed: {e!r}", file=sys.stderr, flush=True)
            with lock:
                state.update(before)
            feed.fail(TRAVEL_ERROR, op=op)
            return {"reply": TRAVEL_ERROR, "kind": "error"}
        if not moved:
            with lock:
                state.update(before)
            (feed.fail if reply in NO_MOVE_REPLIES else feed.done)(reply, op=op)
            if reply == actions.TIMELINE_ERROR:
                return {"reply": reply, "kind": "error", "moving": False}
        return {"reply": reply, "kind": "travel", "moving": bool(moved)}

    def emit(e: dict) -> None:
        with lock:
            events.append(e)
            del events[:-50]

    def work() -> None:
        """Read the inbox and leave a sort proposal; nothing moves until POST /apply."""
        token = None
        feed.start("Reading your inbox")
        try:
            plan = plan_sort(root, deps, emit)
            if all(i is None for i in plan.infos.values()):
                result = ("error", NOT_SIGNED_IN)
            else:
                token = store.put(*proposals.sort_proposal(plan))["token"]
                result = ("proposal", _sort_offer(plan))
        except JobFailed as e:
            print(f"rewind: job failed: {e.__cause__!r}", file=sys.stderr, flush=True)
            result = ("error", str(e))
        except EmptyInbox as e:
            result = ("error", str(e))
        except Exception as e:  # never leave the state stuck on "running"
            result = ("error", f"Something went wrong: {e}")
        (feed.done if result[0] == "proposal" else feed.fail)(result[1])
        with lock:
            state["state"], state["reply"] = result
            sort_token["value"] = token

    def apply_proposal(token: str, item_ids) -> dict:
        """POST /apply: re-validate, then make the approved changes as one checkpointed action."""
        with lock:
            busy = busy_locked() or syncing_locked()
            if busy:
                return busy  # the proposal stays valid for a retry
            got = store.get(token)
            if got is None:
                return {"reply": proposals.EXPIRED, "kind": "error"}
            store.pop(token)
            acting["value"] = True
            proposal, extra = got
            is_sort = proposal.get("kind") == "sort"
            if is_sort and sort_token["value"] == token:
                # filing now: /status must not mistake the spent token for an expired one
                state["state"], state["reply"] = "running", None
        rollback: list[str] = []  # a failed sort's restore, fired after the state is set
        result = ("error", APPLY_ERROR)
        op = feed.start("Filing your documents" if is_sort else "Making your changes")
        try:
            out = proposals.apply(root, replace(deps, restore=rollback.append), proposal, extra,
                                  item_ids, emit)
            out = {**out, "kind": "applied"}
            result = ("done", out["reply"])
        except JobFailed as e:
            print(f"rewind: apply failed: {e.__cause__!r}", file=sys.stderr, flush=True)
            out = {"reply": str(e), "kind": "error"}
            result = ("rolled_back", str(e))
        except ActionCapped as e:
            out = rate_reply(e)
        except Exception as e:
            print(f"rewind: apply failed: {e!r}", file=sys.stderr, flush=True)
            out = {"reply": APPLY_ERROR, "kind": "error"}
        finally:
            (feed.done if out.get("kind") == "applied" else feed.fail)(out["reply"], op=op)
            with lock:
                acting["value"] = False
                if is_sort and sort_token["value"] == token:
                    sort_token["value"] = None
                    state["state"], state["reply"] = result
                if rollback:
                    rollback_pending["value"] = True
        for version in rollback:
            restore_later(version, rollback_delay)
        return out

    def save_uploads(items: list[tuple[str, bytes]]) -> list[str]:
        inbox = root / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        cp = actions.begin(root, deps, "upload", _label(len(items)))
        saved = []
        try:
            changes = []
            for name, data in items:
                dst = _unique(inbox, name)
                dst.write_bytes(data)
                saved.append(dst.name)
                changes.append(history.Change(None, dst.relative_to(root).as_posix(), None,
                                              history.store_blob(root, dst)))
            history.record(root, actor="you", kind="upload", label=_label(len(items)),
                           checkpoint=cp, changes=changes)
        finally:
            actions.commit(root)  # the checkpoint is taken, so the position moves on
        return saved

    def make_calendar() -> dict:
        with lock:
            busy = busy_locked()
            if busy:
                return busy
            acting["value"] = True
        try:
            rows = calendar.dated_rows(deadline_rows(load_manifest(root)))
            if not rows:
                return {"reply": NO_DEADLINES, "kind": "calendar"}
            label = f"Made a calendar with {actions.count(len(rows), 'reminder')}"
            cp = actions.begin(root, deps, "calendar", label)
            try:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                out = root / ICS_PATH
                out.parent.mkdir(parents=True, exist_ok=True)
                sha_old = history.store_blob(root, out) if out.is_file() else None
                out.write_bytes(calendar.build_ics(rows, stamp).encode("utf-8"))
                history.record(root, actor="ai", kind="edit" if sha_old else "create",
                               label=label, checkpoint=cp,
                               changes=[history.Change(ICS_PATH if sha_old else None, ICS_PATH,
                                                       sha_old, history.store_blob(root, out))])
            finally:
                actions.commit(root)
        except ActionCapped as e:
            return rate_reply(e)
        except Exception as e:
            print(f"rewind: calendar failed: {e!r}", file=sys.stderr, flush=True)
            return {"reply": CALENDAR_ERROR, "kind": "error"}
        finally:
            with lock:
                acting["value"] = False
        return {"reply": f"I made a calendar with {actions.count(len(rows), 'reminder')}. "
                         f"Download it: /download?path={ICS_PATH}", "kind": "calendar"}

    def make_draft(request: str) -> dict:
        with lock:
            busy = busy_locked()
            if busy:
                return busy
            acting["value"] = True
        try:
            return {"reply": draft(request, root, deps, today()), "kind": "draft"}
        except RateLimited as e:
            return rate_reply(e)
        except ClaudeLimit as e:
            return {"reply": limit_message(e), "kind": "error"}
        except Exception as e:
            print(f"rewind: draft failed: {e!r}", file=sys.stderr, flush=True)
            return {"reply": DRAFT_ERROR, "kind": "error"}
        finally:
            with lock:
                acting["value"] = False

    def ask_delete(request: str) -> dict:
        with lock:
            busy = busy_locked() or syncing_locked()
            if busy:
                return busy
            acting["value"] = True
        try:
            try:
                paths = pick_paths(request, root, deps)
            except RateLimited as e:
                return rate_reply(e)
            except ClaudeLimit as e:
                return {"reply": limit_message(e), "kind": "error"}
            if not paths:
                return {"reply": NO_PICK, "kind": "answer"}
            proposal = store.put(*proposals.trash_proposal(root, paths))
            reply = (f"I'd move {actions.count(len(paths), 'document')} to the Trash: "
                     + ", ".join(paths) + ". You can recover them anytime.")
            return {"kind": "proposal", "reply": reply, "proposal": proposal}
        except Exception as e:
            print(f"rewind: delete pick failed: {e!r}", file=sys.stderr, flush=True)
            return {"reply": NO_PICK, "kind": "answer"}
        finally:
            with lock:
                acting["value"] = False

    def make_duplicates() -> dict:
        try:  # read-only: nothing moves until the proposal is approved (POST /apply)
            groups = insights.duplicates(root)
            paths = insights.trash_candidates(groups)
            if not paths:
                return {"reply": NO_DUPLICATES, "kind": "answer"}
            reasons = {}
            for g in groups:
                keeper = g["docs"][0]
                for r in g["docs"][1:]:
                    reasons.setdefault(r["path"], f"{'Same file as' if g['reason'] == 'exact' else 'Looks like a copy of'} {keeper.get('title') or keeper['path']}, which I'm keeping")
            proposal = store.put(*proposals.trash_proposal(root, paths, reasons))
            reply = (f"I found {actions.count(len(groups), 'group')} of duplicates. I'd move "
                     f"{actions.count(len(paths), 'document')} to the Trash and keep the oldest of each: "
                     + ", ".join(paths) + ". You can recover them anytime.")
            return {"kind": "proposal", "reply": reply, "proposal": proposal}
        except Exception as e:
            print(f"rewind: duplicates failed: {e!r}", file=sys.stderr, flush=True)
            return {"reply": DUPLICATES_ERROR, "kind": "error"}

    def make_organise(request: str) -> dict:
        with lock:
            busy = busy_locked()
            if busy:
                return busy
            acting["value"] = True
        try:  # read-only: nothing moves until the proposal is approved (POST /apply)
            proposal, extra = proposals.plan_organise(request, root, deps)
            if not proposal["items"]:
                return {"reply": proposals.NO_SUGGESTIONS, "kind": "answer"}
            proposal = store.put(proposal, extra)
            n = len(proposal["items"])
            return {"kind": "proposal", "proposal": proposal,
                    "reply": f"Here's what I'd change — {actions.count(n, 'suggestion')}. "
                             "Approve all, or review them first."}
        except RateLimited as e:
            return rate_reply(e)
        except ClaudeLimit as e:
            return {"reply": limit_message(e), "kind": "error"}
        except Exception as e:
            print(f"rewind: organise failed: {e!r}", file=sys.stderr, flush=True)
            return {"reply": ORGANISE_ERROR, "kind": "error"}
        finally:
            with lock:
                acting["value"] = False

    def make_edit(request: str, path: str | None = None) -> dict:
        """Propose an edit to one text document; nothing changes until POST /apply."""
        with lock:
            busy = busy_locked()
            if busy:
                return busy
            acting["value"] = True
        try:
            if path is None:
                picked = pick_paths(request, root, deps)
                if len(picked) != 1:
                    return {"reply": proposals.EDIT_NO_PICK, "kind": "answer"}
                path, why, _status = proposals.edit_check(root, picked[0])
                if path is None:
                    return {"reply": why, "kind": "answer"}
            made = proposals.plan_edit(root, deps, path, request)
            if isinstance(made, str):
                return {"reply": made, "kind": "answer"}
            proposal = store.put(*made)
            return {"kind": "proposal", "proposal": proposal,
                    "reply": f"Here's my edit to {path.rsplit('/', 1)[-1]}. "
                             "Approve it, or look at the changes first."}
        except RateLimited as e:
            return rate_reply(e)
        except ClaudeLimit as e:
            return {"reply": limit_message(e), "kind": "error"}
        except Exception as e:
            print(f"rewind: edit failed: {e!r}", file=sys.stderr, flush=True)
            return {"reply": EDIT_ERROR, "kind": "error"}
        finally:
            with lock:
                acting["value"] = False

    def make_compare(request: str) -> dict:
        try:
            picked = pick_paths(request, root, deps)
        except RateLimited as e:
            return rate_reply(e)
        except ClaudeLimit as e:
            return {"reply": limit_message(e, readonly=True), "kind": "error"}
        except Exception as e:
            print(f"rewind: compare pick failed: {e!r}", file=sys.stderr, flush=True)
            picked = []
        if len(picked) != 2:
            return {"reply": COMPARE_NEEDS_TWO, "kind": "answer"}
        return compare(root, deps, picked[0], picked[1])[1]

    def make_put_back(request: str) -> dict:
        with lock:
            busy = busy_locked() or syncing_locked()
            if busy:
                return busy
            acting["value"] = True
        try:
            return {"reply": put_back(request, root, deps), "kind": "put_back"}
        except RateLimited as e:
            return rate_reply(e)
        except ClaudeLimit as e:
            return {"reply": limit_message(e), "kind": "error"}
        except Exception as e:
            print(f"rewind: put back failed: {e!r}", file=sys.stderr, flush=True)
            return {"reply": PUT_BACK_ERROR, "kind": "error"}
        finally:
            with lock:
                acting["value"] = False

    def run_action(fn, error: str, kind: str, *, syncing: bool = True) -> dict:
        """A short in-request action under the busy rules (the `acting` flag)."""
        with lock:
            busy = busy_locked() or (syncing_locked() if syncing else None)
            if busy:
                return busy
            acting["value"] = True
        feed.start(ACTION_LABELS.get(kind, "Working on it"))
        try:
            reply = fn()
            (feed.fail if reply in SENTINELS else feed.done)(reply)
            return {"reply": reply, "kind": "error" if reply in SENTINELS else kind}
        except ActionCapped as e:
            feed.fail(rate_reply(e)["reply"])
            return rate_reply(e)
        except Exception as e:
            print(f"rewind: {kind} failed: {e!r}", file=sys.stderr, flush=True)
            feed.fail(error)
            return {"reply": error, "kind": "error"}
        finally:
            with lock:
                acting["value"] = False

    def make_checkpoint(name: str) -> dict:
        return run_action(lambda: save_checkpoint(root, deps, name), TRASH_ERROR, "checkpoint",
                          syncing=False)

    def make_offer(request: str) -> dict:
        try:  # read-only: nothing moves until the user clicks Go (POST /travel)
            return actions.travel_offer(request, root, deps)
        except ClaudeLimit as e:
            return {"reply": limit_message(e, readonly=True), "kind": "error"}
        except Exception as e:
            print(f"rewind: travel offer failed: {e!r}", file=sys.stderr, flush=True)
            return {"reply": OFFER_ERROR, "kind": "error"}

    def make_history() -> dict:
        try:
            return {"reply": actions.history(root, deps), "kind": "answer"}
        except ClaudeLimit as e:
            return {"reply": limit_message(e, readonly=True), "kind": "error"}
        except Exception as e:
            print(f"rewind: history failed: {e!r}", file=sys.stderr, flush=True)
            return {"reply": OFFER_ERROR, "kind": "error"}

    def make_briefing() -> dict:
        try:
            items = calendar.briefing_items(deadline_rows(load_manifest(root)), today())
        except Exception as e:
            print(f"rewind: briefing failed: {e!r}", file=sys.stderr, flush=True)
            return {"reply": BRIEFING_ERROR, "kind": "error"}
        if not items["overdue"] and not items["soon"]:
            return {"reply": NOTHING_URGENT, "kind": "briefing"}
        fallback = _fallback_briefing(items)
        try:
            prompt = ("Write a short, friendly briefing of what needs the user's attention, "
                      "using only these deadlines. Mention overdue ones first.\n\n" + fallback)
            reply = deps.run_claude(prompt).strip() or fallback
        except ClaudeLimit as e:
            return {"reply": limit_message(e, readonly=True), "kind": "error"}
        except Exception as e:
            print(f"rewind: briefing phrasing failed: {e!r}", file=sys.stderr, flush=True)
            reply = fallback
        return {"reply": reply, "kind": "briefing"}

    @app.get("/download")
    def download(path: str):
        filed = (root / "filed").resolve()
        try:
            target = (root / path).resolve()
            ok = target.is_relative_to(filed) and target.is_file()
        except (ValueError, OSError):  # e.g. a NUL byte in the path
            ok = False
        if not ok:
            raise HTTPException(status_code=404, detail="Not found")
        media = "text/calendar" if target.suffix == ".ics" else None
        return FileResponse(target, media_type=media, filename=target.name)

    @app.get("/health")
    def health():
        return {"ok": True, "boot": boot_id}

    add_login_routes(app, token, throttle)

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", headers={
            "Cache-Control": "no-cache", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "frame-ancestors 'none'"})

    # app.js / app.css; the passcode gate above covers these paths too.
    app.mount("/static", _Static(directory=STATIC), name="static")

    @app.get("/status")
    def status():
        with lock:
            got = store.get(sort_token["value"] or "") if state["state"] == "proposal" else None
            if state["state"] == "proposal" and got is None:
                # the sort proposal expired: back to idle, and a new sort works as normal
                state["state"], state["reply"], sort_token["value"] = "idle", None, None
            out = {**state, "memory": memory_state["value"], "events": list(events[-50:]),
                   "activity": feed.snapshot()}
            if got is not None:
                out["proposal"] = got[0]
            return out

    @app.get("/files")
    def files():
        inbox = [n for n in _tree(root / "inbox") if "/" not in n and not n.startswith(".")]
        return {"inbox": inbox, "filed": _tree(root / "filed")}

    @app.post("/upload")
    async def upload(files: list[UploadFile] = File(...)):
        items = []
        skipped = []
        for f in files:
            name = Path((f.filename or "").replace("\\", "/")).name.strip()
            if not name or name.startswith("."):
                continue
            if len(items) >= MAX_FILES:
                skipped.append(f"{name} (only {MAX_FILES} files at a time)")
                continue
            data = await f.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                skipped.append(f"{name} (over {MAX_BYTES // (1024 * 1024)} MB)")
                continue
            items.append((name, data))
        return await run_in_threadpool(add_items, items, skipped)

    def fits(items: list[tuple[str, bytes]]) -> bool:
        """Would these items keep the workspace (inbox + filed + trash) within its caps?"""
        n, size = len(items), sum(len(d) for _, d in items)
        for sub in ("inbox", "filed", "trash"):
            base = root / sub
            if not base.is_dir():
                continue
            for f in base.rglob("*"):
                try:
                    if f.is_file() and f.relative_to(root).as_posix().lower() not in PROTECTED:
                        n += 1
                        size += f.stat().st_size
                except OSError:
                    pass
        return n <= max_workspace_files and size <= max_workspace_bytes

    def add_items(items: list[tuple[str, bytes]], skipped: list[str]):
        """One upload action: busy-locked, one checkpoint, one event. Shared by /upload and
        /load-samples."""
        extra = {"skipped": skipped} if skipped else {}
        if not items:
            return {"saved": [], **extra}
        with lock:
            busy = busy_locked()
            if busy:
                return JSONResponse(busy, status_code=409)
            if not fits(items):
                return JSONResponse({"reply": WORKSPACE_FULL, "kind": "error"}, status_code=409)
            uploading["value"] = True
        feed.start("Adding your documents")
        try:
            saved = save_uploads(items)
            feed.done(f"Added {len(saved)} document{'s' if len(saved) != 1 else ''}")
        except ActionCapped as e:
            feed.fail(rate_reply(e)["reply"])
            return JSONResponse(rate_reply(e), status_code=429)
        except Exception as e:
            print(f"rewind: upload failed: {e!r}", file=sys.stderr, flush=True)
            feed.fail(UPLOAD_ERROR)
            return JSONResponse({"reply": UPLOAD_ERROR, "kind": "error"}, status_code=500)
        finally:
            with lock:
                uploading["value"] = False
        return {"saved": saved, **extra}

    @app.get("/timeline")
    def get_timeline():
        current = read_pos(root)
        try:
            t = actions.timeline(deps, root)
            branch = branches.current(root, deps)
        except Exception as e:
            print(f"rewind: listing checkpoints failed: {e!r}", file=sys.stderr, flush=True)
            return {"current": current, "branch": 1, "points": []}
        return {"current": current, "branch": branch, "points": [
            {"pos": p.pos, "id": p.id, "action": p.action, "kind": p.kind, "time": p.time,
             "branch": p.branch} for p in t.points]}

    @app.post("/travel")
    def post_travel(body: TravelIn):
        return start_travel(lambda d: actions.travel(root, d, body.pos, expect_id=body.id))

    @app.post("/reset-demo")
    def reset_demo():
        return start_travel(lambda d: actions.reset_demo(root, d))

    branches.register(app, root, deps, start_travel)

    register(app, Ctx(root=root, deps=deps, lock=lock, busy_locked=busy_locked,
                      syncing_locked=syncing_locked, run_action=run_action,
                      make_checkpoint=make_checkpoint, start_travel=start_travel,
                      apply_proposal=apply_proposal, today=lambda: today(),
                      edit=lambda path, instruction: make_edit(instruction, path),
                      propose=store.put, add_items=add_items,
                      samples_dir=Path(samples_dir or os.environ.get("REWIND_SAMPLES")
                                       or DEFAULT_SAMPLES),
                      max_files=MAX_FILES, max_bytes=MAX_BYTES))

    @app.post("/chat")
    def chat(body: ChatIn):
        kind = classify(body.message)
        if kind in NEEDS_FILED and not _filed_listing(root):
            inbox = [n for n in _tree(root / "inbox") if "/" not in n and not n.startswith(".")]
            if inbox and kind == "organise":
                kind = "job"  # nothing filed yet: "organise my documents" means sort the inbox
            else:
                return {"reply": empty_workspace_reply(len(inbox)), "kind": "answer"}
        if kind == "organise":
            inbox = [n for n in _tree(root / "inbox") if "/" not in n and not n.startswith(".")]
            if inbox and JOB_RE.match(body.message) and not MY_DOCS_RE.search(body.message):
                kind = "job"  # "organise" with a full inbox means sort it
            else:
                return make_organise(body.message)
        if kind == "start_fresh":
            return {"reply": START_FRESH_ASK, "kind": "confirm", "confirm": "start-fresh"}
        if kind == "revert_all":
            scope = "today" if re.search(r"today", body.message, re.I) else "run"
            return run_action(lambda: revert_scope(root, deps, scope), REVERT_ERROR, "revert")
        if kind == "revert_last":
            return run_action(lambda: history.revert_last(root, deps), REVERT_ERROR, "revert")
        if kind == "job":
            with lock:
                busy = busy_locked() or syncing_locked()
                if busy:
                    return busy
                state["state"], state["reply"] = "running", None
                events.clear()
            threading.Thread(target=work, daemon=True).start()
            return {"reply": JOB_STARTED, "kind": "job_started"}
        if kind == "travel_nl":
            return make_offer(body.message)
        if kind == "put_back":
            return make_put_back(body.message)
        if kind == "checkpoint":
            return make_checkpoint(CHECKPOINT_RE.match(body.message).group("name"))
        if kind == "history":
            return make_history()
        if kind == "draft":
            return make_draft(body.message)
        if kind == "delete":
            return ask_delete(body.message)
        if kind == "duplicates":
            return make_duplicates()
        if kind == "edit":
            return make_edit(body.message)
        if kind == "compare":
            return make_compare(body.message)
        if kind == "summarise":
            return summarise(body.message, root, deps, summary_hold)
        if kind == "calendar":
            return make_calendar()
        if kind == "briefing":
            return make_briefing()
        if kind == "undo":
            return start_travel(lambda d: actions.undo(root, d))
        if kind == "redo":
            return start_travel(lambda d: actions.redo(root, d))
        with lock:
            mem = memory_state["value"]
            retry = mem == "error"
            if retry:  # one retry at a time: flipping to "syncing" under the lock guards it
                memory_state["value"] = "syncing"
                sync_gen["v"] = guard.next()
        if retry:
            threading.Thread(target=boot_sync, daemon=True).start()
            return {"reply": ANSWER_ERROR, "kind": "error"}
        if mem == "syncing":
            return {"reply": SYNCING, "kind": "syncing"}
        try:
            reply = answer(body.message, deps, root)
        except RateLimited as e:
            return rate_reply(e)
        except ClaudeLimit as e:
            return {"reply": limit_message(e, readonly=True), "kind": "error"}
        except Exception as e:
            print(f"rewind: answer failed: {e!r}", file=sys.stderr, flush=True)
            return {"reply": ANSWER_ERROR, "kind": "error"}
        return {"reply": reply, "kind": "answer"}

    return app


def create_real_app():
    """Factory for uvicorn (`uvicorn --factory rewind.app:create_real_app`): the multi-tenant
    app, one private workspace per visitor (rewind.tenancy)."""
    from rewind.tenancy import create_real_tenant_app
    return create_real_tenant_app()


def create_single_app() -> FastAPI:
    """The old single-workspace app over REWIND_DATA, on Sprite checkpoints."""
    import httpx

    from rewind.extract import extract, run_claude
    from rewind.memory import MISSING_URL, Memory, base_url_from_env
    from rewind.snapshots import create_checkpoint, list_checkpoints, restore_checkpoint

    root = Path(os.environ.get("REWIND_DATA", "/home/sprite/rewind-data"))
    for d in ("inbox", "filed", "journal", "state"):
        (root / d).mkdir(parents=True, exist_ok=True)
    pinecone_url = base_url_from_env()
    if pinecone_url is None:  # the app still starts; the boot resync reports memory "error"
        print(f"rewind: {MISSING_URL}", file=sys.stderr, flush=True)
    deps = Deps(
        extract=extract,
        memory=Memory(pinecone_url, httpx.Client(timeout=30)),
        checkpoint=create_checkpoint,
        restore=restore_checkpoint,
        run_claude=run_claude,
        list_checkpoints=list_checkpoints,
        branch_registry=Path(os.environ.get("REWIND_BRANCHES")
                             or root.parent / "rewind-branches.json"),
    )
    return create_app(root, deps, passcode=os.environ.get("REWIND_PASSCODE") or None)
