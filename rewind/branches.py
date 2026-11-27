"""Branching history: Git branches for everyday documents.

Going back in time and then doing something new starts a branch instead of throwing the old
future away. Every checkpoint comment names its branch (`rw|kind|pos|b<id>|label`; the old
4-part form is branch 1, "Main").

* The registry (`deps.branch_registry`, a JSON file next to the workspace's snapshot store, so
  outside the tree and never rewound) holds every branch's metadata and the current branch.
* `state/branch.json` (inside the tree, so snapshots carry it) mirrors the current branch; it
  is the fallback when the registry has no current branch.
* Without a registry path (tests on fakes, the old single-Sprite app) the registry lives in
  `state/branches.json` and so rewinds with the disk: branches still work, but a jump to before
  a fork forgets the newer branch's name.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel, Field

from rewind.state import read_pos
from rewind.timeline import ACTION_KINDS, branch_ids, build_timeline

MAIN = "Main"
MAX_NAME = 40
NO_BRANCH = "I couldn't find that branch."
ALREADY_ON = "You're already on that branch."
EMPTY_BRANCH = "That branch has nothing to go back to."
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock(path: Path) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(Path(path).resolve()), threading.Lock())


def registry_path(root: Path, deps) -> Path:
    p = getattr(deps, "branch_registry", None)
    return Path(p) if p else Path(root) / "state" / "branches.json"


def _main() -> dict:
    return {"id": 1, "parent": None, "fork_pos": None, "name": MAIN, "created": None}


def _load(path: Path) -> dict:
    """{"current": int | None, "branches": {id: meta}} — branch 1 always present."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    out: dict[int, dict] = {1: _main()}
    for k, v in (raw.get("branches") or {}).items() if isinstance(raw.get("branches"), dict) else ():
        if str(k).isdigit() and isinstance(v, dict):
            bid = int(k)
            out[bid] = {"id": bid, "parent": v.get("parent") if type(v.get("parent")) is int else None,
                        "fork_pos": v.get("fork_pos") if type(v.get("fork_pos")) is int else None,
                        "name": str(v.get("name") or (MAIN if bid == 1 else f"Branch {bid}"))[:MAX_NAME],
                        "created": v.get("created")}
    cur = raw.get("current")
    return {"current": cur if type(cur) is int and cur in out else None, "branches": out}


def _save(path: Path, reg: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"current": reg["current"], "branches": {str(k): v for k, v in reg["branches"].items()}}
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def _write_branch_json(root: Path, meta: dict) -> None:
    f = Path(root) / "state" / "branch.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f".{f.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps({k: meta.get(k) for k in ("id", "parent", "fork_pos", "name")}),
                   encoding="utf-8")
    os.replace(tmp, f)


def all_branches(root: Path, deps) -> dict[int, dict]:
    return _load(registry_path(root, deps))["branches"]


def current(root: Path, deps) -> int:
    """The registry's current branch, else state/branch.json's, else 1."""
    reg = _load(registry_path(root, deps))
    if reg["current"] is not None:
        return reg["current"]
    try:
        bid = json.loads((Path(root) / "state" / "branch.json").read_text(encoding="utf-8"))["id"]
        return bid if type(bid) is int and bid >= 1 else 1
    except (OSError, ValueError, KeyError, TypeError):
        return 1


def set_current(root: Path, deps, bid: int) -> None:
    path = registry_path(root, deps)
    with _lock(path):
        reg = _load(path)
        reg["branches"].setdefault(bid, {"id": bid, "parent": None, "fork_pos": None,
                                         "name": f"Branch {bid}", "created": None})
        reg["current"] = bid
        _save(path, reg)
        _write_branch_json(root, reg["branches"][bid])


def _mirror_id(root: Path) -> int | None:
    try:
        return json.loads((Path(root) / "state" / "branch.json").read_text(encoding="utf-8"))["id"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def sync_mirror(root: Path, deps) -> None:
    """Rewrite state/branch.json when it disagrees with the registry's current branch (a
    restore to an ancestor's point brings back that point's copy, or none)."""
    path = registry_path(root, deps)
    with _lock(path):
        reg = _load(path)
        bid = reg["current"]
        if bid is not None and _mirror_id(root) != bid:
            _write_branch_json(root, reg["branches"][bid])


def normal_name(name) -> str:
    """Whitespace collapsed; ValueError if blank or longer than MAX_NAME."""
    name = " ".join(str(name or "").split())
    if not name:
        raise ValueError("Give the branch a name.")
    if len(name) > MAX_NAME:
        raise ValueError(f"Keep branch names to {MAX_NAME} characters.")
    return name


def create(root: Path, deps, parent: int, fork_pos: int, name: str | None = None,
           taken: set[int] = frozenset()) -> int:
    """Register a new branch off `parent` at `fork_pos` and make it current."""
    path = registry_path(root, deps)
    with _lock(path):
        reg = _load(path)
        bid = max(set(reg["branches"]) | set(taken) | {1}) + 1
        reg["branches"][bid] = {
            "id": bid, "parent": parent, "fork_pos": fork_pos,
            "name": " ".join((name or "").split())[:MAX_NAME] or f"Branch {bid}",
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        reg["current"] = bid
        _save(path, reg)
        _write_branch_json(root, reg["branches"][bid])
    return bid


def rename(root: Path, deps, bid: int, name: str) -> bool:
    """False for an unknown branch; ValueError (with a friendly message) for a blank or
    over-long name."""
    name = normal_name(name)
    path = registry_path(root, deps)
    with _lock(path):
        reg = _load(path)
        if bid not in reg["branches"]:
            return False
        reg["branches"][bid]["name"] = name
        _save(path, reg)
        if reg["current"] == bid:
            _write_branch_json(root, reg["branches"][bid])
    return True


def _known(root: Path, deps, cps: list[dict]) -> dict[int, dict]:
    """Registry branches plus any branch a comment names that the registry lost."""
    brs = all_branches(root, deps)
    for bid in branch_ids(cps) - set(brs):
        brs[bid] = {"id": bid, "parent": None, "fork_pos": None, "name": f"Branch {bid}",
                    "created": None}
    return brs


def timeline(root: Path, deps, cps: list[dict] | None = None):
    """The current branch's live timeline."""
    cps = deps.list_checkpoints() if cps is None else cps
    return build_timeline(cps, current(root, deps), _known(root, deps, cps))


def for_action(root: Path, deps, kind: str) -> int:
    """The branch a new checkpoint of `kind` belongs to. An action taken where the current
    branch already has points beyond (we went back) starts a new branch first, so its
    checkpoint is already tagged with it."""
    sync_mirror(root, deps)  # so the checkpoint carries the right state/branch.json
    bid = current(root, deps)
    if kind not in ACTION_KINDS:  # marks and the demo start never fork
        return bid
    try:
        cps = deps.list_checkpoints()
    except Exception as e:  # can't tell: stay on the current branch
        print(f"rewind: listing checkpoints for branching failed: {e!r}", file=sys.stderr, flush=True)
        return bid
    pos = read_pos(root)
    if build_timeline(cps, bid, _known(root, deps, cps)).max_pos <= pos:
        return bid
    return create(root, deps, bid, pos, taken=branch_ids(cps))


def restore_as(root: Path, deps, version: str, bid: int) -> None:
    """Make `bid` current and restore `version`; if the restore raises, the previous current
    branch comes back (so the next action isn't tagged with a branch the disk never reached).
    In the app the restore is deferred; start_travel rolls back the same way on failure."""
    prev = current(root, deps)
    set_current(root, deps, bid)
    try:
        deps.restore(version)
    except Exception:
        set_current(root, deps, prev)
        raise
    sync_mirror(root, deps)


def list_branches(root: Path, deps) -> list[dict]:
    cps = deps.list_checkpoints()
    brs = _known(root, deps, cps)
    cur = current(root, deps)
    out = []
    for bid in sorted(brs):
        meta = brs[bid]
        t = build_timeline(cps, bid, brs)
        tip = t.points[-1] if t.points else None
        out.append({
            "id": bid, "name": meta["name"], "parent": meta["parent"],
            "fork_pos": meta["fork_pos"],
            "tip_id": tip.id if tip else None,
            "tip_label": next((p.action for p in reversed(t.points) if p.action), None),
            "tip_time": tip.time if tip else None,
            "points": len(t.points), "current": bid == cur})
    return out


def switch(root: Path, deps, bid: int) -> str:
    """Mark where we are on the current branch, then restore `bid`'s tip and make it current."""
    from rewind.actions import TIMELINE_ERROR, begin

    try:
        cps = deps.list_checkpoints()
    except Exception as e:
        print(f"rewind: listing checkpoints failed: {e!r}", file=sys.stderr, flush=True)
        return TIMELINE_ERROR
    brs = _known(root, deps, cps)
    if bid not in brs:
        return NO_BRANCH
    if bid == current(root, deps):
        return ALREADY_ON
    if not build_timeline(cps, bid, brs).points:
        return EMPTY_BRANCH
    name = brs[bid]["name"]
    begin(root, deps, "mark", f"Before switching to “{name}”")
    t = build_timeline(deps.list_checkpoints(), bid, brs)
    if not t.points:
        return EMPTY_BRANCH
    restore_as(root, deps, t.points[-1].id, bid)
    return f"Switching to “{name}”."


def new_branch(root: Path, deps, from_pos: int, name: str | None = None) -> str:
    """"Try a different path from here": a new branch off the current one at `from_pos`, made
    current at once, then travel there. The state we leave is marked first, so the old
    branch's tip stays restorable."""
    from rewind.actions import NOT_ON_TIMELINE, TIMELINE_ERROR, begin

    try:
        cps = deps.list_checkpoints()
    except Exception as e:
        print(f"rewind: listing checkpoints failed: {e!r}", file=sys.stderr, flush=True)
        return TIMELINE_ERROR
    cur, here = current(root, deps), read_pos(root)
    brs = _known(root, deps, cps)
    if from_pos != here and build_timeline(cps, cur, brs).get(from_pos) is None:
        return NOT_ON_TIMELINE
    begin(root, deps, "mark", "Before trying a different path")
    cps = deps.list_checkpoints()
    point = build_timeline(cps, cur, brs).get(from_pos)
    if point is None:
        return NOT_ON_TIMELINE
    bid = create(root, deps, cur, from_pos, name, taken=branch_ids(cps))
    if from_pos != here:
        set_current(root, deps, cur)  # restore_as makes it current again
        restore_as(root, deps, point.id, bid)
    label = all_branches(root, deps)[bid]["name"]
    return f"Started “{label}” — whatever you do next goes on this branch."


class SwitchIn(BaseModel):
    id: int


class RenameIn(BaseModel):
    id: int
    name: str = Field(max_length=1000)  # checked after normalising (normal_name)


class NewIn(BaseModel):
    from_pos: int
    name: str | None = Field(default=None, max_length=1000)


def register(app, root: Path, deps, start_travel) -> None:
    """GET /branches, POST /branch/switch, /branch/rename, /branch/new."""

    @app.get("/branches")
    def get_branches():
        try:
            return list_branches(root, deps)
        except Exception as e:
            print(f"rewind: listing branches failed: {e!r}", file=sys.stderr, flush=True)
            return []

    @app.post("/branch/switch")
    def post_switch(body: SwitchIn):
        return start_travel(lambda d: switch(root, d, body.id))

    @app.post("/branch/rename")
    def post_rename(body: RenameIn):
        try:
            ok = rename(root, deps, body.id, body.name)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not ok:
            raise HTTPException(status_code=404, detail=NO_BRANCH)
        return {"id": body.id, "name": all_branches(root, deps)[body.id]["name"]}

    @app.post("/branch/new")
    def post_new(body: NewIn):
        name = None
        if body.name is not None and body.name.strip():
            try:
                name = normal_name(body.name)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
        return start_travel(lambda d: new_branch(root, d, body.from_pos, name))
