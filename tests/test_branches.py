"""Branching history: going back and doing something new starts a branch; nothing is lost."""
import json
import threading

import pytest
from fastapi.testclient import TestClient

from rewind import actions, branches, history
from rewind.actions import begin, commit
from rewind.app import create_app
from rewind.extract import DocInfo
from rewind.jobs import Deps
from rewind.localsnap import LocalSnapshots
from rewind.state import read_pos
from rewind.timeline import activity, build_timeline, format_comment


class Mem:
    def upsert(self, records): pass
    def delete_all(self): pass
    def delete(self, ids): pass
    def search(self, q, k=5): return []


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    for d in ("inbox", "filed", "trash", "journal", "state"):
        (root / d).mkdir(parents=True)
    snaps = LocalSnapshots(root, tmp_path / "snap", tmp_path / "cas")
    info = DocInfo(title="Lease", party="Acme", category="lease", date="2026-01-01",
                   amount=None, currency=None, due_date=None, summary="A lease.")
    deps = Deps(extract=lambda p: info, memory=Mem(), checkpoint=snaps.checkpoint,
                restore=snaps.restore, run_claude=lambda p: "ok",
                list_checkpoints=snaps.list, branch_registry=tmp_path / "snap" / "branches.json")
    return root, deps


def act(root, deps, name, text, kind="upload"):
    begin(root, deps, kind, f"Wrote {name}")
    (root / "inbox" / name).write_text(text)
    commit(root)


def files(root):
    return sorted(p.name for p in (root / "inbox").iterdir())


def labels(t):
    return [(p.pos, p.action) for p in t.points]


def test_old_four_part_comments_are_branch_one_and_token_round_trips():
    assert format_comment("sort", 2, "x") == "rw|sort|2|x"           # branch 1: unchanged
    assert format_comment("sort", 2, "a|b", branch=3) == "rw|sort|2|b3|a/b"
    cps = [{"id": "v1", "create_time": "1", "comment": "rw|upload|0|a"},
           {"id": "v2", "create_time": "2", "comment": "rw|sort|1|b2|b"}]
    t1, t2 = build_timeline(cps), build_timeline(cps, branch=2,
                                                 branches={2: {"parent": 1, "fork_pos": 1}})
    assert labels(t1) == [(0, "a")] and t1.points[0].branch == 1
    assert labels(t2) == [(0, "a"), (1, "b")] and [p.branch for p in t2.points] == [1, 2]
    assert [e["branch"] for e in activity(cps)] == [1, 2]


def test_travel_back_then_act_starts_branch_two_and_keeps_branch_one(ws):
    root, deps = ws
    act(root, deps, "a.txt", "A")
    act(root, deps, "b.txt", "B")
    act(root, deps, "c.txt", "C")
    assert actions.travel(root, deps, 1).startswith("Going back")   # marks pos 3 on branch 1
    assert files(root) == ["a.txt"] and branches.current(root, deps) == 1
    act(root, deps, "x.txt", "X")                                  # at pos 1: a new branch
    assert branches.current(root, deps) == 2
    assert json.loads((root / "state/branch.json").read_text())["id"] == 2
    reg = branches.all_branches(root, deps)
    assert reg[2]["parent"] == 1 and reg[2]["fork_pos"] == 1 and reg[2]["name"] == "Branch 2"
    assert deps.list_checkpoints()[1]["comment"] == "rw|upload|1|b2|Wrote x.txt"

    cps = deps.list_checkpoints()
    one = build_timeline(cps, 1, reg)
    two = build_timeline(cps, 2, reg)
    assert labels(one) == [(0, "Wrote a.txt"), (1, "Wrote b.txt"), (2, "Wrote c.txt"), (3, None)]
    assert labels(two) == [(0, "Wrote a.txt"), (1, "Wrote x.txt")]
    assert labels(actions.timeline(deps, root)) == labels(two)
    assert not any(e["abandoned"] for e in activity(cps, reg))
    assert {e["branch"] for e in activity(cps, reg)} == {1, 2}

    listed = {b["id"]: b for b in branches.list_branches(root, deps)}
    assert listed[1]["tip_id"] == one.points[-1].id and listed[1]["current"] is False
    assert listed[1]["tip_label"] == "Wrote c.txt" and listed[1]["points"] == 4
    assert listed[2]["current"] is True and listed[2]["parent"] == 1 and listed[2]["fork_pos"] == 1


def test_switch_restores_tip_files_exactly_and_back(ws):
    root, deps = ws
    act(root, deps, "a.txt", "A")
    act(root, deps, "b.txt", "B")
    actions.travel(root, deps, 1)
    act(root, deps, "x.txt", "X")
    act(root, deps, "y.txt", "Y")
    assert files(root) == ["a.txt", "x.txt", "y.txt"] and read_pos(root) == 3

    assert "Main" in branches.switch(root, deps, 1)
    assert files(root) == ["a.txt", "b.txt"] and read_pos(root) == 2
    assert (root / "inbox/b.txt").read_text() == "B"
    assert branches.current(root, deps) == 1
    assert json.loads((root / "state/branch.json").read_text())["id"] == 1  # mirror re-synced
    assert branches.switch(root, deps, 1) == branches.ALREADY_ON

    branches.switch(root, deps, 2)                                 # its tip: the switch mark
    assert files(root) == ["a.txt", "x.txt", "y.txt"] and read_pos(root) == 3
    assert branches.current(root, deps) == 2
    assert branches.switch(root, deps, 9) == branches.NO_BRANCH


def test_undo_redo_stay_on_the_current_branch(ws):
    root, deps = ws
    act(root, deps, "a.txt", "A")
    act(root, deps, "b.txt", "B")
    act(root, deps, "c.txt", "C")
    actions.travel(root, deps, 1)
    act(root, deps, "x.txt", "X")                                  # branch 2 forks at 1
    actions.undo(root, deps)                                       # back to pos 1 on branch 2
    actions.undo(root, deps)                                       # pos 0: branch 1's point
    assert files(root) == [] and branches.current(root, deps) == 2
    actions.redo(root, deps)
    actions.redo(root, deps)                                       # x, never b/c
    assert files(root) == ["a.txt", "x.txt"] and branches.current(root, deps) == 2
    assert actions.redo(root, deps) == actions.NOTHING_REDO


def test_branch_from_a_branch_and_new_branch_without_action(ws):
    root, deps = ws
    act(root, deps, "a.txt", "A")
    act(root, deps, "b.txt", "B")
    actions.travel(root, deps, 1)
    act(root, deps, "x.txt", "X")                                  # branch 2
    reply = branches.new_branch(root, deps, 0, "Clean slate")      # branch 3 from pos 0
    assert "Clean slate" in reply and files(root) == [] and branches.current(root, deps) == 3
    assert branches.all_branches(root, deps)[3]["parent"] == 2
    act(root, deps, "z.txt", "Z")                                  # stays on branch 3
    assert branches.current(root, deps) == 3
    t3 = actions.timeline(deps, root)
    assert labels(t3) == [(0, "Wrote z.txt")]
    branches.switch(root, deps, 2)
    assert files(root) == ["a.txt", "x.txt"]
    assert branches.new_branch(root, deps, 7) == actions.NOT_ON_TIMELINE


def test_rename(ws):
    root, deps = ws
    assert branches.rename(root, deps, 1, "  Plan A  ") is True
    assert branches.all_branches(root, deps)[1]["name"] == "Plan A"
    assert branches.rename(root, deps, 5, "x") is False
    with pytest.raises(ValueError):
        branches.rename(root, deps, 1, "   ")


def _ai_edit(root, deps, name, text):
    """An AI edit with a revertable event, like work.edit records."""
    old = history.store_blob(root, root / "inbox" / name)
    begin(root, deps, "edit", f"Edited {name}")
    (root / "inbox" / name).write_text(text)
    new = history.store_blob(root, root / "inbox" / name)
    history.record(root, actor="ai", kind="edit", label=f"Edited {name}", checkpoint="x",
                   changes=[history.Change(f"inbox/{name}", f"inbox/{name}", old, new)])
    commit(root)


def test_revert_and_global_rewind_follow_the_current_branch(ws):
    from rewind.workspace import revert_scope
    root, deps = ws
    act(root, deps, "a.txt", "A")
    _ai_edit(root, deps, "a.txt", "A by AI")                       # only on branch 1
    actions.travel(root, deps, 1)                                  # before the AI edit
    act(root, deps, "n.txt", "N")                                  # branch 2
    assert history.revert_last(root, deps) == history.NO_AI       # branch 2's log has no AI edit
    assert revert_scope(root, deps, "run") == history.NO_AI

    branches.switch(root, deps, 1)
    assert (root / "inbox/a.txt").read_text() == "A by AI"
    assert "reversed" in revert_scope(root, deps, "run")
    assert (root / "inbox/a.txt").read_text() == "A"
    # going back on branch 1 again forks (branch 3) rather than losing the revert
    assert branches.current(root, deps) == 1
    actions.travel(root, deps, 1)
    act(root, deps, "m.txt", "M")
    reg = branches.all_branches(root, deps)
    assert branches.current(root, deps) == 3 and reg[3]["parent"] == 1 and reg[3]["fork_pos"] == 1
    one = build_timeline(deps.list_checkpoints(), 1, reg)
    assert (2, "Rewound 1 operation") in labels(one)


class App:
    """A fresh engine after every restore, like tenancy recycling the instance."""

    def __init__(self, root, deps):
        self.root, self.deps, self.restored = root, deps, threading.Event()
        self.fresh()

    def fresh(self):
        self.restored.clear()
        self.c = TestClient(create_app(self.root, self.deps, restore_delay=0, sync_on_start=False,
                                       on_restored=self.restored.set))

    def travel(self, path, body):
        r = self.c.post(path, json=body).json()
        if r.get("moving"):
            assert self.restored.wait(5)
            self.fresh()
        return r


@pytest.fixture
def app(ws):
    return App(*ws)


def test_endpoints(app):
    root, deps = app.root, app.deps
    act(root, deps, "a.txt", "A")
    act(root, deps, "b.txt", "B")
    assert app.travel("/travel", {"pos": 1})["moving"] is True
    act(root, deps, "x.txt", "X")
    c = app.c

    t = c.get("/timeline").json()
    assert t["branch"] == 2 and [p["branch"] for p in t["points"]] == [1, 2]
    bs = c.get("/branches").json()
    assert [b["id"] for b in bs] == [1, 2] and [b["current"] for b in bs] == [False, True]
    assert set(bs[0]) == {"id", "name", "parent", "fork_pos", "tip_id", "tip_label",
                          "tip_time", "points", "current"}
    assert "branch" in c.get("/activity").json()["audit"][0]

    r = app.travel("/branch/switch", {"id": 1})
    assert r["kind"] == "travel" and r["moving"] is True
    c = app.c
    assert files(root) == ["a.txt", "b.txt"]
    assert c.get("/timeline").json()["branch"] == 1

    assert c.post("/branch/rename", json={"id": 2, "name": "Plan B"}).json()["name"] == "Plan B"
    assert c.post("/branch/rename", json={"id": 9, "name": "x"}).status_code == 404
    r = c.post("/branch/rename", json={"id": 2, "name": "x" * 41})
    assert r.status_code == 400 and "40" in r.json()["detail"]
    assert c.post("/branch/rename", json={"id": 2, "name": " Plan   " + "y" * 34}).status_code == 200
    assert c.post("/branch/rename", json={"id": 2, "name": "Plan B"}).status_code == 200
    assert c.post("/branch/rename", json={"id": 2, "name": "  "}).status_code == 400

    assert app.travel("/branch/new", {"from_pos": 0, "name": "Fresh"})["moving"] is True
    c = app.c
    assert files(root) == [] and c.get("/timeline").json()["branch"] == 3
    assert [b["name"] for b in c.get("/branches").json()] == ["Main", "Plan B", "Fresh"]


def test_app_switch_rewrites_branch_and_pos_json(app):
    root, deps = app.root, app.deps
    act(root, deps, "a.txt", "A")
    act(root, deps, "b.txt", "B")
    app.travel("/travel", {"pos": 1})
    act(root, deps, "x.txt", "X")
    app.travel("/branch/switch", {"id": 1})
    assert json.loads((root / "state/branch.json").read_text())["id"] == 1
    assert read_pos(root) == 2
    app.travel("/branch/switch", {"id": 2})
    assert json.loads((root / "state/branch.json").read_text())["id"] == 2
    assert read_pos(root) == 2 and files(root) == ["a.txt", "x.txt"]


def test_failed_restore_rolls_the_current_branch_back(app):
    root, deps = app.root, app.deps
    act(root, deps, "a.txt", "A")
    act(root, deps, "b.txt", "B")
    app.travel("/travel", {"pos": 1})
    act(root, deps, "x.txt", "X")                                  # on branch 2
    failed = threading.Event()

    def boom(version):
        failed.set()
        raise RuntimeError("disk full")
    deps.restore = boom
    app.fresh()
    assert app.c.post("/branch/switch", json={"id": 1}).json()["moving"] is True
    assert failed.wait(5)
    for _ in range(250):
        if app.c.get("/status").json()["state"] == "error":
            break
        threading.Event().wait(0.02)
    assert app.c.get("/status").json()["state"] == "error"
    assert branches.current(root, deps) == 2                       # not the target branch
    assert json.loads((root / "state/branch.json").read_text())["id"] == 2
    act(root, deps, "y.txt", "Y")
    assert deps.list_checkpoints()[1]["comment"].startswith("rw|upload|2|b2|")

    # without the app (the restore raises synchronously) it rolls back too
    for go in (lambda: branches.switch(root, deps, 1),
               lambda: branches.new_branch(root, deps, 0, "Nope")):
        with pytest.raises(RuntimeError):
            go()
        assert branches.current(root, deps) == 2


def test_branch_routes_busy_while_travelling(app):
    root, deps = app.root, app.deps
    act(root, deps, "a.txt", "A")
    act(root, deps, "b.txt", "B")
    real, gate = deps.restore, threading.Event()
    deps.restore = lambda v: (gate.wait(5), real(v))[1]
    app.fresh()
    assert app.c.post("/travel", json={"pos": 1}).json()["moving"] is True
    try:
        assert app.c.post("/branch/switch", json={"id": 1}).json()["kind"] == "busy"
        assert app.c.post("/branch/new", json={"from_pos": 0}).json()["kind"] == "busy"
    finally:
        gate.set()
    assert app.restored.wait(5)


def test_registry_is_per_workspace(tmp_path):
    from rewind.tenancy import local_deps
    a, b = "a" * 32, "b" * 32
    made = {}
    for ws_id in (a, b):
        root = tmp_path / "ws" / ws_id
        for d in ("inbox", "filed", "trash", "journal", "state"):
            (root / d).mkdir(parents=True)
        made[ws_id] = (root, local_deps(tmp_path, ws_id, extract=lambda p: None,
                                        run_claude=lambda p: "", memory=Mem()))
    root, deps = made[a]
    assert deps.branch_registry == tmp_path / "snap" / a / "branches.json"
    act(root, deps, "a.txt", "A")
    act(root, deps, "b.txt", "B")
    actions.travel(root, deps, 0)
    act(root, deps, "x.txt", "X")
    assert branches.current(root, deps) == 2
    assert (tmp_path / "snap" / a / "branches.json").is_file()
    assert not (root / "state" / "branches.json").exists()           # outside the tree
    broot, bdeps = made[b]
    assert branches.current(broot, bdeps) == 1 and set(branches.all_branches(broot, bdeps)) == {1}
    assert not (tmp_path / "snap" / b / "branches.json").exists()
