import hashlib
import time

import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind import history
from rewind.app import create_app
from rewind.state import save_manifest


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed", "journal", "state"):
        (tmp_path / d).mkdir()
    return tmp_path


def make(root, samples=None, run_claude=None):
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    if run_claude:
        deps.run_claude = run_claude
    app = create_app(root, deps, restore_delay=0, rollback_delay=0, sync_on_start=False,
                     samples_dir=samples)
    return TestClient(app), sprite, deps


def wait(c, want, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        s = c.get("/status").json()
        if s["state"] == want:
            return s
        time.sleep(0.02)
    raise AssertionError(s)


def stages(c):
    return [s["stage"] for s in c.get("/status").json()["activity"]["steps"]]


def test_idle_activity_shape(root):
    c, _, _ = make(root)
    act = c.get("/status").json()["activity"]
    assert act.pop("id") > 0  # time-based base: ids never restart at 0 per engine
    assert act == {"op": None, "state": "idle", "steps": []}


def test_sort_then_apply_emit_ordered_stages(root):
    (root / "inbox/a.txt").write_text("a")
    (root / "inbox/b.txt").write_text("b")
    c, _, _ = make(root)
    c.post("/chat", json={"message": "sort my documents"})
    s = wait(c, "proposal")
    act = s["activity"]
    assert act["state"] == "done" and act["op"]
    st = [x["stage"] for x in act["steps"]]
    assert st.count("read") == 2 and st.count("extract") == 2 and st[-1] == "done"
    assert all(x["t"] for x in act["steps"])
    c.post("/apply", json={"token": s["proposal"]["token"], "item_ids": "all"})
    wait(c, "done")
    act = c.get("/status").json()["activity"]
    st = [x["stage"] for x in act["steps"]]
    assert act["state"] == "done"
    assert st[0] == "checkpoint" and st[-1] == "done"
    assert "folder" in st and st.count("move") == 2
    assert st.index("folder") < st.index("move") < st.index("memory") < st.index("done")
    assert all("path" in x for x in act["steps"] if x["stage"] in ("move", "folder"))


def seed_doc(root):
    (root / "filed/Notes").mkdir(parents=True, exist_ok=True)
    (root / "filed/Notes/n.md").write_text("hello")
    save_manifest(root, {"doc-n": {"_id": "doc-n", "title": "N", "path": "filed/Notes/n.md"}})


def test_trash_revert_recover_edit_restore_steps(root):
    seed_doc(root)
    c, _, _ = make(root)
    tok = c.post("/trash-proposal", json={"paths": ["filed/Notes/n.md"]}).json()["proposal"]["token"]
    c.post("/apply", json={"token": tok, "item_ids": "all"})
    st = stages(c)
    assert st[0] == "checkpoint" and "trash" in st and st[-1] == "done"
    ev = history.events(root)[-1]["id"]
    c.post("/revert", json={"event_id": ev})
    st = stages(c)
    assert "restore" in st and st[-1] == "done"
    c.post("/revert-all", json={"scope": "today"})  # nothing AI: still ends cleanly
    assert c.get("/status").json()["activity"]["state"] in ("done", "failed")


def test_recover_emits_recover(root):
    seed_doc(root)
    c, _, _ = make(root)
    tok = c.post("/trash-proposal", json={"paths": ["filed/Notes/n.md"]}).json()["proposal"]["token"]
    c.post("/apply", json={"token": tok, "item_ids": "all"})
    tp = c.get("/trash").json()["items"][0]["trash_path"]
    c.post("/recover", json={"trash_path": tp})
    assert "recover" in stages(c)


def test_edit_and_restore_version(root):
    seed_doc(root)
    c, _, _ = make(root, run_claude=lambda p: "hello world")
    r = c.post("/edit", json={"path": "filed/Notes/n.md", "instruction": "add world"}).json()
    c.post("/apply", json={"token": r["proposal"]["token"], "item_ids": "all"})
    assert "edit" in stages(c) and "memory" in stages(c)
    sha = hashlib.sha256(b"hello").hexdigest()
    c.post("/restore-version", json={"path": "filed/Notes/n.md", "sha": sha})
    assert "restore" in stages(c)


def test_failure_ends_failed(root):
    c, _, _ = make(root)
    c.post("/recover", json={"trash_path": "trash/nope"})
    a = c.get("/status").json()["activity"]
    assert a["state"] == "failed" and a["steps"][-1]["stage"] == "done"


def test_load_samples_and_start_fresh(root, tmp_path):
    s = tmp_path / "samples"
    s.mkdir()
    (s / "a.txt").write_bytes(b"one")
    c, _, _ = make(root, samples=s)
    c.post("/load-samples")
    a = c.get("/status").json()["activity"]
    assert a["state"] == "done" and a["steps"][0]["stage"] == "checkpoint"
    c.post("/start-fresh", json={"confirm": True})
    assert "trash" in stages(c)


def test_travel_steps(root):
    (root / "inbox/a.txt").write_text("a")
    c, sprite, _ = make(root)
    c.post("/chat", json={"message": "sort my documents"})
    s = wait(c, "proposal")
    c.post("/apply", json={"token": s["proposal"]["token"], "item_ids": "all"})
    wait(c, "done")
    c.post("/travel", json={"pos": 0})
    end = time.time() + 5
    while time.time() < end and "Rebuilding memory" not in str(c.get("/status").json()["activity"]):
        time.sleep(0.02)
    a = c.get("/status").json()["activity"]
    texts = " ".join(x["text"] for x in a["steps"])
    assert "Saving where you are" in texts and "Restoring snapshot" in texts
    assert "Rebuilding memory" in texts


def test_failed_apply_stays_failed_after_rollback(root):
    (root / "inbox/a.txt").write_text("a")
    c, sprite, deps = make(root)
    c.post("/chat", json={"message": "sort my documents"})
    s = wait(c, "proposal")

    def boom(records):
        raise RuntimeError("pinecone down")
    deps.memory.upsert = boom
    c.post("/apply", json={"token": s["proposal"]["token"], "item_ids": "all"})
    end = time.time() + 5
    while time.time() < end and not sprite.restored:
        time.sleep(0.02)
    time.sleep(0.1)  # let restore_now finish its bookkeeping
    a = c.get("/status").json()["activity"]
    assert sprite.restored and a["state"] == "failed" and a["steps"][-1]["stage"] == "done"
    assert not any("Restoring snapshot" in x["text"] for x in a["steps"])


def test_noop_travel_replies_fail_the_feed(root):
    c, _, _ = make(root)
    c.post("/chat", json={"message": "undo"})
    a = c.get("/status").json()["activity"]
    assert a["state"] == "failed" and "Nothing to undo" in a["steps"][-1]["text"]


def test_stale_op_cannot_touch_newer_feed():
    from rewind.activity import Activity
    a = Activity()
    old = a.start("one")
    a.fail("bad", op=old)
    new = a.start("two")
    a.done("late", op=old)
    a.step("restore", "late", op=old)
    snap = a.snapshot()
    assert snap["op"] == "two" and snap["state"] == "running" and snap["steps"] == []
    a.fail("x", op=new)
    a.done("y", op=new)  # already finished: ignored
    assert a.snapshot()["state"] == "failed" and len(a.snapshot()["steps"]) == 1


def test_step_path_truncated():
    from rewind.activity import Activity
    a = Activity()
    a.start("x")
    a.step("move", "m", path="p" * 900)
    assert len(a.snapshot()["steps"][0]["path"]) == 300
