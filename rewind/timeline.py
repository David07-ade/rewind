"""Pure time-machine model built from Sprite checkpoint history."""
import re
from dataclasses import dataclass, field

ACTION_KINDS = {"upload", "sort", "draft", "calendar", "delete", "restore-files",
                "trash", "recover", "purge", "checkpoint", "organise", "move", "rename",
                "edit", "revert"}
# rw|kind|pos|label (branch 1, the pre-branch form) or rw|kind|pos|b<id>|label. Labels never
# contain "|", so the branch token is unambiguous.
_COMMENT = re.compile(r"^rw\|([a-z-]+)\|(\d+)\|(?:b(\d+)\|)?(.*)$", re.DOTALL)


def format_comment(kind: str, pos: int, label: str, branch: int = 1) -> str:
    label = " ".join(label.split("\n")).replace("|", "/")[:80]
    tag = "" if branch == 1 else f"b{branch}|"
    return f"rw|{kind}|{pos}|{tag}{label}"


def parse_comment(comment: str | None) -> tuple[str, int, int, str] | None:
    """(kind, pos, branch, label) for an rw| comment, else None."""
    m = _COMMENT.match(comment or "")
    if not m:
        return None
    return m.group(1), int(m.group(2)), int(m.group(3) or 1), m.group(4)


@dataclass
class Point:
    pos: int
    id: str
    time: str
    action: str | None
    kind: str | None
    branch: int = 1


@dataclass
class Timeline:
    points: list[Point] = field(default_factory=list)
    _demo_start: Point | None = None

    def get(self, pos: int) -> Point | None:
        return next((p for p in self.points if p.pos == pos), None)

    @property
    def max_pos(self) -> int:
        return max((p.pos for p in self.points), default=-1)

    def demo_start(self) -> Point | None:
        return self._demo_start


def _id_num(cp_id: str) -> int:
    m = re.search(r"\d+", cp_id)
    return int(m.group()) if m else -1


def _since_deploy(checkpoints: list[dict]) -> list[dict]:
    """Checkpoints after the last deploy, oldest first."""
    cps = sorted(
        (c for c in checkpoints if c.get("id") != "Current"),
        key=lambda c: (c.get("create_time", ""), _id_num(c.get("id", ""))),
    )
    cut = -1
    for i, c in enumerate(cps):
        if (c.get("comment") or "").startswith("rewind: deployed"):
            cut = i
    return cps[cut + 1:]


def _parsed(checkpoints: list[dict]) -> list[tuple]:
    """[(checkpoint, kind, pos, branch, label)] after the deploy cutoff, oldest first."""
    return [(c, *p) for c in _since_deploy(checkpoints) if (p := parse_comment(c.get("comment")))]


def _chain(branch: int, branches: dict | None) -> list[tuple[int, int | None]]:
    """[(branch id, highest pos it contributes)], the root first and `branch` itself last
    (None: no limit). An ancestor contributes up to the lowest fork below it."""
    out, limit, seen, b = [(branch, None)], None, {branch}, branch
    while True:
        meta = (branches or {}).get(b) or {}
        parent, fork = meta.get("parent"), meta.get("fork_pos")
        if type(parent) is not int or type(fork) is not int or parent in seen:
            break
        limit = fork if limit is None else min(limit, fork)
        out.append((parent, limit))
        seen.add(parent)
        b = parent
    return list(reversed(out))


def branch_ids(checkpoints: list[dict]) -> set[int]:
    """Every branch id a checkpoint comment names (after the deploy cutoff)."""
    return {bid for _c, _k, _p, bid, _l in _parsed(checkpoints)}


def build_timeline(checkpoints: list[dict], branch: int = 1,
                   branches: dict[int, dict] | None = None) -> Timeline:
    """The live line of `branch`: each ancestor's points up to where the line forked off it,
    then the branch's own points. `branches` maps id -> {"parent", "fork_pos", ...}. Other
    branches are never truncated; within one branch, old (pre-branch) history still is."""
    parsed = _parsed(checkpoints)

    demo: Point | None = None
    for c, kind, _pos, bid, _label in parsed:
        if kind == "demo-start":
            demo = Point(0, c["id"], c.get("create_time", ""), None, None, bid)

    entries: dict[int, tuple[dict, int]] = {}
    actions: dict[int, tuple[str, str] | None] = {}
    for b, limit in _chain(branch, branches):
        for c, kind, pos, bid, label in parsed:
            if bid != b or (limit is not None and pos > limit):
                continue
            if kind in ACTION_KINDS or kind == "demo-start":
                for p in [p for p in entries if p > pos]:
                    del entries[p]
                    actions.pop(p, None)
                entries[pos] = (c, bid)
                actions[pos] = None if kind == "demo-start" else (label, kind)
                entries.pop(pos + 1, None)
                actions.pop(pos + 1, None)
            elif kind == "mark":
                entries[pos] = (c, bid)
            # unknown kinds that parse are ignored
    # The point this branch forked at: an ancestor's action there led to the ancestor's
    # future, not this branch's, so until the branch acts there it is a plain state.
    fork = ((branches or {}).get(branch) or {}).get("fork_pos")
    if type(fork) is int and fork in actions and not any(
            bid == branch and pos == fork and kind in ACTION_KINDS
            for _c, kind, pos, bid, _l in parsed):
        actions[fork] = None

    points = []
    for pos in sorted(entries):
        c, bid = entries[pos]
        label, kind = actions.get(pos) or (None, None)
        points.append(Point(pos, c["id"], c.get("create_time", ""), label, kind, bid))
    return Timeline(points=points, _demo_start=demo)


AI_KINDS = {"sort", "draft", "calendar", "organise", "move", "rename", "edit", "revert"}
MARK_LABEL = "Restored to an earlier point"


def activity(checkpoints: list[dict], branches: dict[int, dict] | None = None) -> list[dict]:
    """Every rw| checkpoint after the deploy cutoff, oldest first, for the audit view.

    `branch` is the branch the entry was made on. `abandoned` means the entry is on no
    branch's live line any more: old (pre-branch) history where a new action after going back
    truncated it, or a newer mark at the same position replaced it. A mark with no later
    action is still the redo point, so it stays live.
    """
    out = _parsed(checkpoints)
    ids = {bid for _c, _k, _p, bid, _l in out} | set(branches or {}) | {1}
    live = {p.id for b in ids for p in build_timeline(checkpoints, b, branches).points}
    return [{
        "id": c.get("id"),
        "time": c.get("create_time", ""),
        "kind": kind,
        "label": MARK_LABEL if kind == "mark" else label,
        "actor": "restore" if kind == "mark" else "ai" if kind in AI_KINDS else "you",
        "branch": bid,
        "abandoned": c.get("id") not in live,
    } for c, kind, _pos, bid, label in out]
