"""Multi-tenant Rewind: every visitor gets a private workspace, with optional accounts.

The outer app (create_tenant_app) owns the cross-site check, passcode gate, body caps, login
throttle, /health, /static and the /account routes. Everything else is forwarded to that
visitor's own engine, a `create_app(...)` instance over REWIND_DATA/ws/<id>/, found from the
signed cookie `rw_ws`.

Layout under the data root:
    ws/<id>/        the workspace (inbox, filed, trash, journal, state)
    snap/<id>/      its snapshot manifests (rewind.localsnap), outside the workspace
    cas/            snapshot file content, shared and deduplicated by sha
    touch/<id>      mtime = when the workspace was last used
    accounts.json   email -> {salt, hash (scrypt), ws}
    secret          the cookie-signing key, when REWIND_SECRET is not set
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from rewind.app import (DEFAULT_SAMPLES, STATIC, LoginThrottle, Limits, TOO_MANY, _Static,
                        add_login_routes, client_key, create_app, make_gate, passcode_token)
from rewind.jobs import Deps, sample_sha_fn
from rewind.limits import DISK_FULL_MSG, WorkspaceFull, budget_exempt
from rewind.localsnap import LocalSnapshots
from rewind.state import ResyncGuard, write_pos
from rewind.timeline import format_comment

WS_COOKIE = "rw_ws"
COOKIE_AGE = 365 * 24 * 3600
WS_DIRS = ("inbox", "filed", "trash", "journal", "state")
_ID = re.compile(r"[0-9a-f]{32}")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
HOUR = 3600.0
DAY = 86400.0

MAX_LIVE = 64             # engine instances kept in memory
MAX_WORKSPACES = 400      # workspaces on disk
IDLE_DAYS = 7             # an anonymous workspace untouched this long may be removed at the cap
ACCOUNT_IDLE_DAYS = 30    # ...and one with an account (the account goes with it)
EMPTY_IDLE = HOUR         # ...or an anonymous one never used (no action after its start)
NEW_PER_IP = 20           # new workspaces per client (IPv4 address / IPv6 /64) per hour
SIGNUPS_PER_IP = 3        # successful signups per client per hour
SCRYPT_SLOTS = 4          # password hashes in flight at once, all clients together
DISK_BUDGET = 300 * 1024 * 1024  # per workspace: its files + history blobs + its snapshot blobs
MIN_FREE = 1024 ** 3      # uploads stop when the data disk has less free than this
TOUCH_EVERY = 60.0

FULL = "Rewind is full right now — try again later."
TOO_MANY_NEW = "Too many new workspaces from here — try again later."
NO_WORKSPACE = "Your workspace session is missing — reload the page."
EMAIL_TAKEN = "That email already has an account — sign in instead."
WS_TAKEN = "This workspace already has an account — sign out first to make another."
BAD_EMAIL = "That doesn't look like an email address."
BAD_PASSWORD = "Use a password of at least 8 characters."
BAD_LOGIN = "That email and password don't match."
CROSS_SITE = "Blocked a cross-site request."
NEED_JSON = "Send this as JSON."
NO_ACCOUNT_LOGOUT = ("This workspace has no account yet — create one first, or you'd lose "
                     "access to it.")
TOO_MANY_SIGNUPS = "Too many new accounts from here — try again later."
SCRYPT_BUSY = "Lots of sign-ins right now — try again in a moment."
DISK_LOW = "Rewind is nearly out of space right now — try again later."
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}
PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Rewind</title>
<body style="font-family:system-ui,sans-serif;max-width:26rem;margin:20vh auto;padding:0 1rem;line-height:1.5">
<h1>Rewind</h1><p>{note}</p></body>"""


def _log(msg: str) -> None:
    print(f"rewind: {msg}", file=sys.stderr, flush=True)


def valid_id(ws_id) -> bool:
    return isinstance(ws_id, str) and _ID.fullmatch(ws_id) is not None


def _write_secret(path: Path) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".secret.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(secrets.token_hex(32))
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_secret(data_root: Path) -> bytes:
    """REWIND_SECRET from the env; else REWIND_DATA/secret, generated once with mode 0600
    (and regenerated if it is empty or too short to be one)."""
    env = os.environ.get("REWIND_SECRET", "").strip()
    if env:
        if len(env) < 32:
            _log("warning: REWIND_SECRET is shorter than 32 characters")
        return env.encode()
    path = Path(data_root) / "secret"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    value = path.read_text(encoding="ascii").strip()
    if len(value) < 32:
        if value:
            _log(f"warning: {path} was too short; generated a new secret")
        _write_secret(path)
        value = path.read_text(encoding="ascii").strip()
    return value.encode()


def local_deps(data_root: Path, ws_id: str, *, extract, run_claude, memory) -> Deps:
    """Fresh per-workspace Deps: time travel on that workspace's own LocalSnapshots."""
    if not valid_id(ws_id):
        raise ValueError("bad workspace id")
    data_root = Path(data_root)
    snaps = LocalSnapshots(data_root / "ws" / ws_id, data_root / "snap" / ws_id,
                           data_root / "cas")
    return Deps(extract=extract, memory=memory, checkpoint=snaps.checkpoint,
                restore=snaps.restore, run_claude=run_claude, list_checkpoints=snaps.list,
                branch_registry=data_root / "snap" / ws_id / "branches.json")


class Busy(Exception):
    pass


class _Window:
    """Events per key in a rolling window (for the per-client creation/signup throttles)."""

    def __init__(self, limit: int, window: float, clock):
        self.limit, self.window, self.clock = limit, window, clock
        self.hits: dict[str, deque[float]] = {}
        self.lock = threading.Lock()

    def _prune(self, now: float) -> None:
        for k in list(self.hits):
            q = self.hits[k]
            while q and q[0] <= now - self.window:
                q.popleft()
            if not q:
                del self.hits[k]

    def full(self, key: str) -> bool:
        with self.lock:
            self._prune(self.clock())
            return len(self.hits.get(key, ())) >= self.limit

    def add(self, key: str) -> None:
        with self.lock:
            self.hits.setdefault(key, deque()).append(self.clock())


# ---------------------------------------------------------------- accounts

def _hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, **SCRYPT).hex()


class Accounts:
    """accounts.json, outside every workspace. One lock; every write is atomic (tmp + replace).
    At most SCRYPT_SLOTS password hashes run at once; past that, Busy."""

    def __init__(self, path: Path, scrypt_slots: int = SCRYPT_SLOTS):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(scrypt_slots)
        self._dummy_salt = secrets.token_bytes(16)
        self._dummy = _hash(secrets.token_hex(8), self._dummy_salt)
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.data = {"version": 1, "accounts": {}}
        self.data.setdefault("accounts", {})
        self._owner = {r["ws"]: email for email, r in self.data["accounts"].items()}

    def _hash(self, password: str, salt: bytes) -> str:
        if not self.slots.acquire(blocking=False):
            raise Busy()
        try:
            return _hash(password, salt)
        finally:
            self.slots.release()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".accounts.", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def owner_of(self, ws_id: str) -> str | None:
        with self.lock:
            return self._owner.get(ws_id)

    def signup(self, email: str, password: str, ws_id: str,
               can_bind: Callable[[], bool] = lambda: True) -> str | None:
        """None on success, else the refusal message. can_bind is re-checked under the lock
        (the workspace may be being reclaimed). Raises Busy when the hash slots are full."""
        salt = secrets.token_bytes(16)
        digest = self._hash(password, salt)  # slow: outside the lock
        with self.lock:
            if not can_bind():
                return NO_WORKSPACE
            if email in self.data["accounts"]:
                return EMAIL_TAKEN
            if ws_id in self._owner:
                return WS_TAKEN
            self.data["accounts"][email] = {"salt": salt.hex(), "hash": digest, "ws": ws_id,
                                            "created": int(time.time())}
            try:
                self._save()
            except Exception:
                del self.data["accounts"][email]
                raise
            self._owner[ws_id] = email
        return None

    def verify(self, email: str, password: str) -> str | None:
        """The account's workspace id, or None. Costs one scrypt whether or not it exists."""
        with self.lock:
            rec = self.data["accounts"].get(email)
        if rec is None:
            hmac.compare_digest(self._hash(password, self._dummy_salt), self._dummy)
            return None
        good = hmac.compare_digest(self._hash(password, bytes.fromhex(rec["salt"])), rec["hash"])
        return rec["ws"] if good and valid_id(rec["ws"]) else None

    def release_ws(self, ws_id: str, expected_owner: str | None) -> bool:
        """For a reclaim: True if ws_id is still owned by expected_owner (None = anonymous),
        and then drop that account. Under the lock, so a concurrent signup can't slip in."""
        with self.lock:
            owner = self._owner.get(ws_id)
            if owner != expected_owner:
                return False
            if owner is not None:
                rec = self.data["accounts"].pop(owner)
                try:
                    self._save()
                except Exception:
                    self.data["accounts"][owner] = rec
                    raise
                del self._owner[ws_id]
            return True


# ---------------------------------------------------------------- registry

@dataclass
class Instance:
    ws_id: str
    app: FastAPI
    deps: Deps
    active: int = 0
    built: float = field(default_factory=time.time)


class Full(Exception):
    pass


class TooManyNew(Exception):
    pass


def _start(app: FastAPI) -> None:
    """Run the engine's startup (it starts the boot resync). Mounted apps get no lifespan."""
    async def enter():
        await app.router.lifespan_context(app).__aenter__()

    asyncio.run(enter())


def _tree_bytes(base: Path) -> int:
    total = 0
    for dirpath, _dirs, names in os.walk(base):
        for n in names:
            try:
                total += os.lstat(os.path.join(dirpath, n)).st_size
            except OSError:
                pass
    return total


class Registry:
    """Workspaces on disk plus an LRU of live engine instances."""

    def __init__(self, data_root: Path, deps_factory, limits: Limits, accounts: Accounts, *,
                 engine_kw: dict, clock, max_live: int, max_workspaces: int, idle_days: float,
                 account_idle_days: float, new_per_ip: int, disk_budget: int):
        self.data = Path(data_root)
        self.ws_dir, self.snap_dir, self.cas = self.data / "ws", self.data / "snap", self.data / "cas"
        self.touch_dir = self.data / "touch"
        for d in (self.ws_dir, self.snap_dir, self.cas, self.touch_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.deps_factory, self.limits, self.accounts = deps_factory, limits, accounts
        self.engine_kw, self.clock = dict(engine_kw), clock
        self.max_live, self.max_workspaces = max_live, max_workspaces
        self.idle, self.account_idle = idle_days * DAY, account_idle_days * DAY
        self.new_by_ip = _Window(new_per_ip, HOUR, clock)
        self.disk_budget = disk_budget
        self.lock = threading.RLock()
        self.create_lock = threading.Lock()
        self.live: OrderedDict[str, Instance] = OrderedDict()
        self.deleting: set[str] = set()  # being removed: no new requests reach these
        self._building: dict[str, threading.Lock] = {}
        self.touched: dict[str, float] = {}
        self._snap_usage: dict[str, tuple[set, set, int]] = {}  # ws -> (manifests, shas, bytes)
        self._usage_lock = threading.Lock()
        self._guards: dict[str, ResyncGuard] = {}

    def resync_guard(self, ws_id: str) -> ResyncGuard:
        """The one guard every engine of this workspace shares (so recycles can't interleave
        Pinecone resyncs)."""
        with self.lock:
            return self._guards.setdefault(ws_id, ResyncGuard())

    # -- paths
    def root(self, ws_id: str) -> Path:
        if not valid_id(ws_id):
            raise ValueError("bad workspace id")
        return self.ws_dir / ws_id

    def exists(self, ws_id: str) -> bool:
        return valid_id(ws_id) and ws_id not in self.deleting and self.root(ws_id).is_dir()

    def ids(self) -> list[str]:
        try:
            return [p.name for p in self.ws_dir.iterdir() if valid_id(p.name) and p.is_dir()]
        except FileNotFoundError:
            return []

    # -- touch
    def touch(self, ws_id: str, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self.touched.get(ws_id, 0.0) < TOUCH_EVERY:
            return
        if not self.exists(ws_id):  # never recreate the touch file of a deleted workspace
            return
        self.touched[ws_id] = now
        p = self.touch_dir / ws_id
        try:
            p.touch(exist_ok=True)
            os.utime(p, (now, now))
        except OSError:
            pass

    def last_used(self, ws_id: str) -> float:
        for p in (self.touch_dir / ws_id, self.root(ws_id)):
            try:
                return p.stat().st_mtime
            except OSError:
                continue
        return 0.0

    # -- create / delete
    def init_workspace(self, ws_id: str) -> None:
        """Make the workspace dirs, position 0 and the start checkpoint."""
        root = self.root(ws_id)
        for d in WS_DIRS:
            (root / d).mkdir(parents=True, exist_ok=True)
        write_pos(root, 0)
        self.touch(ws_id, force=True)
        deps = self.deps_factory(ws_id)
        deps.checkpoint(format_comment("demo-start", 0, "Start"))  # the "beginning" point

    def new_workspace(self, key: str) -> str:
        """A new workspace for client `key`. At the cap, one idle workspace is reclaimed; its
        Pinecone namespace and files are removed after the create lock is released."""
        victim = None
        with self.create_lock:
            if self.new_by_ip.full(key):
                raise TooManyNew()
            with self.lock:
                count = len([i for i in self.ids() if i not in self.deleting])
            if count >= self.max_workspaces:
                victim = self._pick_victim(self.clock())
                if victim is None:
                    raise Full()
            ws_id = secrets.token_hex(16)
            self.init_workspace(ws_id)
            self.new_by_ip.add(key)
        if victim is not None:
            try:
                self.delete(victim)
            finally:
                with self.lock:
                    self.deleting.discard(victim)
        return ws_id

    def candidates(self, now: float) -> list[tuple[int, float, str, str | None]]:
        """Reclaimable workspaces, best first: never-used anonymous (idle >= 1 h), then
        anonymous idle >= idle_days, then ones with an account idle >= account_idle_days;
        oldest first within each. (rank, -age, id, owner)."""
        out = []
        for ws_id in self.ids():
            if ws_id in self.deleting:
                continue
            owner = self.accounts.owner_of(ws_id)
            age = now - self.last_used(ws_id)
            if owner is None and age >= EMPTY_IDLE and self._never_used(ws_id):
                out.append((0, -age, ws_id, None))
            elif owner is None and age >= self.idle:
                out.append((1, -age, ws_id, None))
            elif owner is not None and age >= self.account_idle:
                out.append((2, -age, ws_id, owner))
        return sorted(out)

    def _pick_victim(self, now: float) -> str | None:
        """Mark one reclaimable workspace as deleting (and drop its account, if any)."""
        for _rank, _age, ws_id, owner in self.candidates(now):
            with self.lock:
                inst = self.live.get(ws_id)
                if inst is not None and (inst.active or self._busy(inst)):
                    continue
                self.deleting.add(ws_id)
                self.live.pop(ws_id, None)
            try:
                ok = self.accounts.release_ws(ws_id, owner)  # re-checks the owner
            except Exception as e:
                _log(f"workspace cleanup: account release failed: {e!r}")
                ok = False
            if ok:
                return ws_id
            with self.lock:
                self.deleting.discard(ws_id)
        return None

    def _never_used(self, ws_id: str) -> bool:
        try:
            return sum(1 for p in (self.snap_dir / ws_id).glob("*.json")) <= 1
        except OSError:
            return False

    def delete(self, ws_id: str) -> None:
        """Remove a workspace: its Pinecone namespace, files, snapshot store and touch file.
        Shared CAS blobs are left in place (another workspace may use them)."""
        if not valid_id(ws_id):
            return
        try:
            self.deps_factory(ws_id).memory.delete_all()
        except Exception as e:
            _log(f"workspace cleanup: memory delete failed: {e!r}")
        for p in (self.ws_dir / ws_id, self.snap_dir / ws_id):
            shutil.rmtree(p, ignore_errors=True)
        try:
            (self.touch_dir / ws_id).unlink()
        except OSError:
            pass
        self.touched.pop(ws_id, None)
        with self.lock:
            self._guards.pop(ws_id, None)
        with self._usage_lock:
            self._snap_usage.pop(ws_id, None)

    # -- instances
    def _busy(self, inst: Instance) -> bool:
        try:
            return bool(inst.app.state.is_busy())
        except Exception:
            return True

    def _build(self, ws_id: str) -> Instance:
        deps = self.deps_factory(ws_id)  # fresh: Limits.apply wraps deps in place
        app = create_app(self.root(ws_id), deps, gate=False, limits=self.limits, resync_guard=self.resync_guard(ws_id), ws_key=ws_id,
                         on_restored=lambda: self.recycle(ws_id), **self.engine_kw)
        limit_gate = deps.action_gate

        def gate():
            if not budget_exempt.get():  # Trash / empty Trash / remove samples shrink the data
                self.check_budget(ws_id)
            if limit_gate is not None:
                limit_gate()

        deps.action_gate = gate
        _start(app)
        return Instance(ws_id, app, deps)

    def _take(self, ws_id: str) -> Instance | None:
        """The live instance, marked in use. Call with self.lock held."""
        inst = self.live.get(ws_id)
        if inst is not None:
            self.live.move_to_end(ws_id)
            inst.active += 1
        return inst

    def acquire(self, ws_id: str) -> Instance | None:
        """The live engine for ws_id (built if needed, outside the registry lock), or None if
        the workspace is gone or being deleted."""
        with self.lock:
            if not self.exists(ws_id):
                return None
            inst = self._take(ws_id)
            if inst is None:
                build_lock = self._building.setdefault(ws_id, threading.Lock())
        if inst is None:
            try:
                with build_lock:  # one builder per workspace; others wait and reuse its result
                    with self.lock:
                        gone = not self.exists(ws_id)
                        inst = None if gone else self._take(ws_id)
                    if inst is None and not gone:
                        fresh = self._build(ws_id)
                        with self.lock:
                            if self.exists(ws_id):  # not deleted meanwhile
                                inst = self._take(ws_id)
                                if inst is None:
                                    self.live[ws_id] = fresh
                                    inst = self._take(ws_id)
                                self._evict()
            finally:
                with self.lock:
                    if self._building.get(ws_id) is build_lock and not build_lock.locked():
                        del self._building[ws_id]
            if inst is None:
                return None
        self.touch(ws_id)
        return inst

    def release(self, inst: Instance) -> None:
        with self.lock:
            inst.active -= 1

    def _evict(self) -> None:
        """Drop least-recently-used idle instances past max_live; never a busy one."""
        if len(self.live) <= self.max_live:
            return
        for ws_id in list(self.live):
            if len(self.live) <= self.max_live:
                break
            inst = self.live[ws_id]
            if inst.active or self._busy(inst):
                continue
            del self.live[ws_id]

    def recycle(self, ws_id: str) -> None:
        """After a restore: a fresh engine (new boot id) for this workspace only."""
        try:
            fresh = self._build(ws_id)
        except Exception as e:
            _log(f"recycle failed, dropping the instance: {e!r}")
            with self.lock:
                self.live.pop(ws_id, None)  # the next request builds a fresh one
            return
        with self.lock:
            if ws_id in self.deleting:
                return
            self.live[ws_id] = fresh
            self.live.move_to_end(ws_id)

    # -- disk budget
    def usage(self, ws_id: str) -> int:
        """Approximate bytes this workspace holds: its files (with history blobs) plus each
        unique CAS blob its snapshots reference, counted in full even when another workspace
        shares it, plus the manifests themselves."""
        data = _tree_bytes(self.root(ws_id))
        store = self.snap_dir / ws_id
        with self._usage_lock:
            seen, shas, total = self._snap_usage.get(ws_id, (set(), set(), 0))
            try:
                manifests = [p for p in store.glob("*.json") if p.name not in seen]
            except OSError:
                manifests = []
            for p in manifests:
                try:
                    raw = p.read_bytes()
                    tree = json.loads(raw).get("tree", {})
                except (OSError, ValueError, AttributeError):
                    continue
                seen.add(p.name)
                total += len(raw)
                for sha in tree.values() if isinstance(tree, dict) else ():
                    if isinstance(sha, str) and sha not in shas and re.fullmatch(r"[0-9a-f]{64}", sha):
                        shas.add(sha)
                        try:
                            total += (self.cas / sha).stat().st_size
                        except OSError:
                            pass
            self._snap_usage[ws_id] = (seen, shas, total)
        return data + total

    def over_budget(self, ws_id: str, incoming: int = 0) -> bool:
        return self.usage(ws_id) + incoming > self.disk_budget

    def check_budget(self, ws_id: str) -> None:
        if self.over_budget(ws_id):
            raise WorkspaceFull(DISK_FULL_MSG)


# ---------------------------------------------------------------- the outer app

class Credentials(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=1024)


def _cookie_headers(name: str, value: str | None, secure: bool) -> list[tuple[bytes, bytes]]:
    r = Response()
    if value is None:
        r.delete_cookie(name, path="/", secure=secure, httponly=True, samesite="lax")
    else:
        r.set_cookie(name, value, max_age=COOKIE_AGE, path="/", secure=secure, httponly=True,
                     samesite="lax")
    return [(k, v) for k, v in r.raw_headers if k == b"set-cookie"]


def _err(reply: str, status: int) -> JSONResponse:
    return JSONResponse({"reply": reply, "kind": "error"}, status_code=status)


def _page(note: str, status: int) -> HTMLResponse:
    return HTMLResponse(PAGE.format(note=html.escape(note)), status_code=status,
                        headers={"Cache-Control": "no-store", "Retry-After": "60"})


def _cross_site(request: Request) -> bool:
    """A state-changing request from another site: Sec-Fetch-Site says so, or Origin is
    present and is not this host."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return False
    if request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
        return True
    origin = request.headers.get("origin")
    if origin is None:
        return False
    host = request.headers.get("host", "").strip().lower()
    try:
        netloc = urlsplit(origin.strip()).netloc.lower()
    except ValueError:
        return True
    return not netloc or netloc != host


def create_tenant_app(data_root: Path, deps_factory: Callable[[str], Deps],
                      passcode: str | None = None, *, secret: bytes | str | None = None,
                      limits: Limits | None = None, clock=time.time,
                      engine_kw: dict | None = None, max_live: int = MAX_LIVE,
                      max_workspaces: int = MAX_WORKSPACES, idle_days: float = IDLE_DAYS,
                      account_idle_days: float = ACCOUNT_IDLE_DAYS,
                      new_per_ip: int = NEW_PER_IP, signups_per_ip: int = SIGNUPS_PER_IP,
                      scrypt_slots: int = SCRYPT_SLOTS, disk_budget: int = DISK_BUDGET,
                      min_free: int = MIN_FREE, secure_cookie: bool = True) -> FastAPI:
    """deps_factory(ws_id) -> fresh Deps for that workspace (see local_deps). One Limits is
    shared by every engine. engine_kw goes to each create_app (restore_delay, samples_dir...)."""
    data_root = Path(data_root)
    data_root.mkdir(parents=True, exist_ok=True)
    key = secret if secret is not None else load_secret(data_root)
    key = key.encode() if isinstance(key, str) else key
    limits = limits or Limits(clock)
    accounts = Accounts(data_root / "accounts.json", scrypt_slots)
    engine_kw = dict(engine_kw or {})
    samples_dir = (engine_kw.get("samples_dir") or os.environ.get("REWIND_SAMPLES")
                   or DEFAULT_SAMPLES)
    shared_cache, sample_shas = data_root / "shared" / "extract_cache.json", sample_sha_fn(samples_dir)
    make_deps_for = deps_factory

    def deps_factory(ws_id: str) -> Deps:  # noqa: F811 - every workspace shares the sample cache
        d = make_deps_for(ws_id)
        d.shared_cache, d.sample_shas = shared_cache, sample_shas
        return d

    registry = Registry(data_root, deps_factory, limits, accounts, engine_kw=engine_kw,
                        clock=clock, max_live=max_live, max_workspaces=max_workspaces,
                        idle_days=idle_days, account_idle_days=account_idle_days,
                        new_per_ip=new_per_ip, disk_budget=disk_budget)
    signups = _Window(signups_per_ip, HOUR, clock)

    def sign(ws_id: str) -> str:
        return ws_id + "." + hmac.new(key, b"ws:" + ws_id.encode(), hashlib.sha256).hexdigest()

    def workspace_of(cookie: str | None) -> str | None:
        """The verified workspace id from the cookie, or None (bad signature, bad id, gone)."""
        if not cookie or "." not in cookie:
            return None
        ws_id, _, _sig = cookie.partition(".")
        if not valid_id(ws_id):
            return None
        if not hmac.compare_digest(sign(ws_id).encode(), cookie.encode()):
            return None
        return ws_id if registry.exists(ws_id) else None

    def disk_low() -> bool:
        try:
            return shutil.disk_usage(data_root).free < min_free
        except OSError:
            return False

    token = passcode_token(passcode)
    throttle = LoginThrottle(clock)

    app = FastAPI(title="Rewind")
    app.state.registry, app.state.limits, app.state.accounts = registry, limits, accounts
    app.state.login_failures = throttle.failures
    app.middleware("http")(make_gate(token))

    @app.middleware("http")
    async def same_site_only(request: Request, call_next):
        """Runs before the gate: no state change may come from another site."""
        if _cross_site(request):
            return _err(CROSS_SITE, 403)
        if request.method == "POST" and request.url.path.startswith("/account/"):
            ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _err(NEED_JSON, 415)
        return await call_next(request)

    add_login_routes(app, token, throttle)
    app.mount("/static", _Static(directory=STATIC), name="static")

    # -- accounts
    @app.get("/account")
    def get_account(request: Request):
        ws_id = workspace_of(request.cookies.get(WS_COOKIE))
        return {"email": accounts.owner_of(ws_id) if ws_id else None}

    def _clean(body: Credentials) -> tuple[str, str]:
        return body.email.strip().lower(), body.password

    @app.post("/account/signup")
    def signup(body: Credentials, request: Request):
        ws_id = workspace_of(request.cookies.get(WS_COOKIE))
        if ws_id is None:
            return _err(NO_WORKSPACE, 401)
        email, password = _clean(body)
        if len(email) > 254 or not _EMAIL.match(email):
            return _err(BAD_EMAIL, 400)
        if len(password) < 8:
            return _err(BAD_PASSWORD, 400)
        who = client_key(request)
        if throttle.blocked(who):
            return _err(TOO_MANY, 429)
        if signups.full(who):
            return _err(TOO_MANY_SIGNUPS, 429)
        try:
            refused = accounts.signup(email, password, ws_id,
                                      can_bind=lambda: registry.exists(ws_id))
        except Busy:
            return _err(SCRYPT_BUSY, 429)
        if refused == NO_WORKSPACE:
            return _err(NO_WORKSPACE, 401)
        if refused:
            throttle.fail(who)  # slows probing for which emails have accounts
            return _err(refused, 409)
        signups.add(who)
        _log("account created")
        return {"email": email}

    @app.post("/account/login")
    def account_login(body: Credentials, request: Request):
        who = client_key(request)
        if throttle.blocked(who):
            return _err(TOO_MANY, 429)
        email, password = _clean(body)
        try:
            target = accounts.verify(email, password)
        except Busy:
            return _err(SCRYPT_BUSY, 429)
        if target is None:
            throttle.fail(who)
            return _err(BAD_LOGIN, 401)
        if not registry.root(target).is_dir():  # never expected, but start it afresh
            registry.init_workspace(target)
        current = workspace_of(request.cookies.get(WS_COOKIE))
        r = JSONResponse({"email": email, "switched": current != target})
        r.raw_headers.extend(_cookie_headers(WS_COOKIE, sign(target), secure_cookie))
        registry.touch(target, force=True)
        return r

    @app.post("/account/logout")
    def account_logout(request: Request):
        ws_id = workspace_of(request.cookies.get(WS_COOKIE))
        if ws_id is not None and accounts.owner_of(ws_id) is None:
            return _err(NO_ACCOUNT_LOGOUT, 409)  # the cookie is the only key to it
        r = JSONResponse({"email": None})
        r.raw_headers.extend(_cookie_headers(WS_COOKIE, None, secure_cookie))
        return r

    # -- everything else: the visitor's own engine
    async def dispatch(scope, receive, send):
        if scope["type"] != "http":
            return
        request = Request(scope)
        path, method = scope["path"], scope["method"]
        ws_id = workspace_of(request.cookies.get(WS_COOKIE))
        set_cookie: list[tuple[bytes, bytes]] = []
        if ws_id is None:
            if path == "/health":
                return await JSONResponse({"ok": True})(scope, receive, send)
            if not (method == "GET" and path == "/"):
                return await _err(NO_WORKSPACE, 401)(scope, receive, send)
            try:
                ws_id = await run_in_threadpool(registry.new_workspace, client_key(request))
            except Full:
                return await _page(FULL, 503)(scope, receive, send)
            except TooManyNew:
                return await _page(TOO_MANY_NEW, 429)(scope, receive, send)
            set_cookie = _cookie_headers(WS_COOKIE, sign(ws_id), secure_cookie)
        if method == "POST" and path in ("/upload", "/load-samples"):
            if await run_in_threadpool(disk_low):
                return await _err(DISK_LOW, 409)(scope, receive, send)
            try:
                incoming = int(request.headers.get("content-length", 0))
            except ValueError:
                incoming = 0
            if path == "/load-samples" and samples_dir:
                incoming = await run_in_threadpool(_tree_bytes, Path(samples_dir))
            if await run_in_threadpool(registry.over_budget, ws_id, incoming):
                return await _err(DISK_FULL_MSG, 409)(scope, receive, send)
        inst = await run_in_threadpool(registry.acquire, ws_id)
        if inst is None:
            return await _err(NO_WORKSPACE, 401)(scope, receive, send)

        async def send_with_cookie(message):
            if set_cookie and message["type"] == "http.response.start":
                message = {**message, "headers": list(message.get("headers", [])) + set_cookie}
            await send(message)

        try:
            await inst.app(scope, receive, send_with_cookie)
        finally:
            registry.release(inst)

    app.mount("/", dispatch, name="workspaces")
    return app


def create_real_tenant_app() -> FastAPI:
    """The deployed app: REWIND_DATA, real Claude, Pinecone namespace ws-<id> per workspace."""
    import httpx

    from rewind.extract import extract, run_claude
    from rewind.memory import MISSING_URL, Memory, base_url_from_env

    data = Path(os.environ.get("REWIND_DATA", "/home/sprite/rewind-data"))
    pinecone_url = base_url_from_env()
    if pinecone_url is None:  # the app still starts; each boot resync reports memory "error"
        _log(MISSING_URL)
    client = httpx.Client(timeout=30)

    def factory(ws_id: str) -> Deps:
        return local_deps(data, ws_id, extract=extract, run_claude=run_claude,
                          memory=Memory(pinecone_url, client, namespace=f"ws-{ws_id}"))

    return create_tenant_app(data, factory, passcode=os.environ.get("REWIND_PASSCODE") or None)
