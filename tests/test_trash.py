import json
import threading
import time
from datetime import date

import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind import history, work
from rewind.app import create_app
from rewind.intents import classify
from rewind.state import load_manifest, read_pos, save_manifest

MANIFEST = {
    "doc-a": {"_id": "doc-a", "title": "Cafe receipt", "path": "filed/Receipts/a.pdf"},
    "doc-x": {"_id": "doc-x", "title": "Electric bill", "due_date": "2026-12-09",
              "party": "Power Co", "path": "filed/Bills/x.pdf"},
}
PICK = '{"paths": ["filed/Receipts/a.pdf"]}'


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed/Receipts", "filed/Bills", "journal", "state"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "filed/Receipts/a.pdf").write_text("a")
    (tmp_path / "filed/Bills/x.pdf").write_text("x")
    save_manifest(tmp_path, dict(MANIFEST))
    return tmp_path


def client(root, gate=None):
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    deps.run_claude = lambda p: PICK
    upserts = []
    deps.memory.upsert = upserts.append
    if gate is not None:
        deps.checkpoint = lambda c: (gate.wait(5), sprite.checkpoint(c))[1]
    app = create_app(root, deps, restore_delay=0, sync_on_start=False,
                     today=lambda: date(2026, 11, 25))
    return TestClient(app), sprite, deps, upserts


def test_delete_approved_moves_to_trash_and_updates_manifest_pinecone_deadlines(root):
    (root / "filed/deadlines.ics").write_text("old")
    c, sprite, deps, _ = client(root)
    deps.run_claude = lambda p: '{"paths": ["filed/Bills/x.pdf"]}'
    r = c.post("/chat", json={"message": "delete the bills"}).json()
    assert r["kind"] == "proposal"
    done = c.post("/apply", json={"token": r["proposal"]["token"], "item_ids": "all"}).json()
    assert done["reply"] == "Moved 1 document to Trash. You can recover them anytime."
    assert not (root / "filed/Bills/x.pdf").exists()
    assert (root / "trash/e1/Bills/x.pdf").read_text() == "x"
    assert sprite.comments() == ["rw|trash|0|Moved 1 document to Trash"]
    assert "doc-x" not in load_manifest(root) and deps.memory.deleted == [["doc-x"]]
    assert "Power Co" not in (root / "filed/deadlines.md").read_text(encoding="utf-8")
    assert b"Electric" not in (root / "filed/deadlines.ics").read_bytes()
    [ev] = history.events(root)
    assert ev["kind"] == "trash" and ev["actor"] == "ai" and ev["id"] == "e1"
    assert ev["changes"][0]["before"] == "filed/Bills/x.pdf"
    assert ev["changes"][0]["after"] == "trash/e1/Bills/x.pdf"
    assert [t["trash_path"] for t in c.get("/trash").json()["items"]] == ["trash/e1/Bills/x.pdf"]
    assert read_pos(root) == 1


def test_recover_restores_path_manifest_and_upserts(root):
    c, sprite, deps, upserts = client(root)
    work.trash_paths(root, deps, ["filed/Bills/x.pdf"], "you")
    tp = work.list_trash(root)[0]["trash_path"]
    r = c.post("/recover", json={"trash_path": tp}).json()
    assert "x.pdf" in r["reply"]
    assert (root / "filed/Bills/x.pdf").read_text() == "x" and not (root / tp).exists()
    assert load_manifest(root)["doc-x"]["path"] == "filed/Bills/x.pdf"
    assert upserts and upserts[0][0]["_id"] == "doc-x"
    assert "Power Co" in (root / "filed/deadlines.md").read_text(encoding="utf-8")
    assert work.list_trash(root) == []
    assert sprite.comments()[-1].startswith("rw|recover|1|")
    last = history.events(root)[-1]
    assert last["kind"] == "recover" and last["actor"] == "you"
    assert last["changes"][0]["before"] == tp
    assert last["changes"][0]["after"] == "filed/Bills/x.pdf"


def test_recover_name_collision_is_unique(root):
    _, _, deps, upserts = client(root)
    work.trash_paths(root, deps, ["filed/Bills/x.pdf"], "you")
    (root / "filed/Bills/x.pdf").write_text("new")
    work.recover(root, deps, work.list_trash(root)[0]["trash_path"])
    assert (root / "filed/Bills/x.pdf").read_text() == "new"
    assert (root / "filed/Bills/x-2.pdf").read_text() == "x"
    assert [r["path"] for r in load_manifest(root).values()
            if r["title"] == "Electric bill"] == ["filed/Bills/x-2.pdf"]


def test_recover_unknown_is_refused_without_checkpoint(root):
    _, sprite, deps, _ = client(root)
    assert work.recover(root, deps, "trash/e9/../../state/index.json") == work.NOT_IN_TRASH
    assert sprite.comments() == []


def test_purge_requires_confirm_and_removes(root):
    c, sprite, deps, _ = client(root)
    work.trash_paths(root, deps, ["filed/Bills/x.pdf"], "you")
    assert c.post("/trash/empty", json={}).status_code == 400
    assert c.post("/trash/empty", json={"confirm": False}).status_code == 400
    assert (root / "trash/e1/Bills/x.pdf").exists()
    r = c.post("/trash/empty", json={"confirm": True}).json()
    assert r["reply"] == work.PURGE_REPLY
    assert not (root / "trash").exists() and work.list_trash(root) == []
    assert sprite.comments()[-1] == "rw|purge|1|Emptied the Trash"
    last = history.events(root)[-1]
    assert last["kind"] == "purge" and last["label"] == "Emptied the Trash"
    assert c.post("/trash/empty", json={"confirm": True}).json()["reply"] == work.TRASH_EMPTY


def test_named_checkpoint_intent_and_endpoint_create_point(root):
    assert classify("save a checkpoint called before taxes") == "checkpoint"
    assert classify("Create checkpoint") == "checkpoint"
    assert classify("save a checkpointer") == "question"
    c, sprite, _, _ = client(root)
    r = c.post("/chat", json={"message": "save a checkpoint called before taxes"}).json()
    assert r["reply"] == "Saved a checkpoint: \u201cbefore taxes\u201d."
    r2 = c.post("/checkpoint", json={"name": "Tidy"}).json()
    assert "Tidy" in r2["reply"]
    c.post("/checkpoint", json={})
    assert sprite.comments() == ["rw|checkpoint|0|before taxes", "rw|checkpoint|1|Tidy",
                                 "rw|checkpoint|2|Checkpoint"]
    kinds = [e["kind"] for e in history.events(root)]
    assert kinds == ["checkpoint"] * 3 and history.events(root)[0]["changes"] == []
    pts = c.get("/timeline").json()["points"]
    assert [p["action"] for p in pts] == ["before taxes", "Tidy", "Checkpoint", None][:len(pts)]
    assert [p["kind"] for p in pts if p["action"]] == ["checkpoint"] * 3


def test_trash_busy_refused(root):
    c, sprite, deps, _ = client(root)
    work.trash_paths(root, deps, ["filed/Bills/x.pdf"], "you")
    tp = work.list_trash(root)[0]["trash_path"]
    gate = threading.Event()
    c2, _, _, _ = client(root, gate=gate)
    t = threading.Thread(target=lambda: c2.post("/chat", json={"message": "write a letter"}))
    t.start()
    time.sleep(0.3)
    try:
        assert c2.post("/recover", json={"trash_path": tp}).json()["kind"] == "busy"
        assert c2.post("/trash/empty", json={"confirm": True}).json()["kind"] == "busy"
        assert c2.post("/checkpoint", json={"name": "x"}).json()["kind"] == "busy"
    finally:
        gate.set()
        t.join()
    assert (root / tp).exists()


def test_recover_collision_keeps_live_record_and_vector(root):
    _, _, deps, upserts = client(root)
    work.trash_paths(root, deps, ["filed/Bills/x.pdf"], "you")
    (root / "filed/Bills/x.pdf").write_text("new")
    m = load_manifest(root)
    m["doc-x"] = {"_id": "doc-x", "title": "New bill", "path": "filed/Bills/x.pdf"}
    save_manifest(root, m)
    work.recover(root, deps, work.list_trash(root)[0]["trash_path"])
    m = load_manifest(root)
    assert m["doc-x"]["title"] == "New bill" and m["doc-x"]["path"] == "filed/Bills/x.pdf"
    [old] = [r for r in m.values() if r["path"] == "filed/Bills/x-2.pdf"]
    assert old["title"] == "Electric bill" and old["_id"] != "doc-x" and m[old["_id"]] is old
    assert upserts[0][0]["_id"] == old["_id"]


def test_recover_missing_file_is_refused_without_checkpoint(root):
    _, sprite, deps, _ = client(root)
    work.trash_paths(root, deps, ["filed/Bills/x.pdf"], "you")
    tp = work.list_trash(root)[0]["trash_path"]
    (root / tp).unlink()
    n = len(sprite.comments())
    assert work.recover(root, deps, tp) == work.NOT_IN_TRASH
    assert len(sprite.comments()) == n


def test_trash_midloop_failure_leaves_no_untracked_files(root, monkeypatch):
    _, _, deps, _ = client(root)
    real = work.shutil.move
    calls = []

    def flaky(a, b):
        calls.append(a)
        if len(calls) == 2:
            raise OSError("disk")
        return real(a, b)

    monkeypatch.setattr(work.shutil, "move", flaky)
    with pytest.raises(OSError):
        work.trash_paths(root, deps, ["filed/Bills/x.pdf", "filed/Receipts/a.pdf"], "you")
    tracked = set(json.loads((root / "state/trash.json").read_text()))
    on_disk = {p.relative_to(root).as_posix() for p in (root / "trash").rglob("*") if p.is_file()}
    assert on_disk == tracked and len(on_disk) == 1
