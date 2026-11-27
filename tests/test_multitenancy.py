"""Engine changes for multi-tenancy: per-instance boot id, memory namespace, shared limits,
gate=False, on_restored, the workspace cap and Start fresh."""
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind import history, work
from rewind.actions import begin, commit
from rewind.app import Limits, create_app
from rewind.intents import classify
from rewind.limits import RateLimited
from rewind.memory import Memory
from rewind.state import load_manifest, save_manifest

BASE = "https://api.sprites.dev/v1/gateway/pinecone/X/indexes/rewind-docs"
FULL = "Your workspace is full — move some documents to the Trash and empty it."


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed/Bills", "journal", "state"):
        (tmp_path / d).mkdir(parents=True)
    return tmp_path


def make(root, **kw):
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    kw.setdefault("restore_delay", 0)
    app = create_app(root, deps, sync_on_start=False, **kw)
    return TestClient(app), app, deps, sprite


# ---- memory namespace ----

def test_memory_namespace_in_every_path():
    seen = []

    def handler(req):
        seen.append((str(req.url), req.content))
        return httpx.Response(200, json={})

    m = Memory(BASE, httpx.Client(transport=httpx.MockTransport(handler)), namespace="ws-abc")
    m.upsert([{"_id": "a", "text": "t"}])
    m.search("q")
    m.delete(["a"])
    m.delete_all()
    assert seen[0][0] == BASE + "/records/namespaces/ws-abc/upsert"
    assert seen[1][0] == BASE + "/records/namespaces/ws-abc/search"
    assert json.loads(seen[2][1])["namespace"] == "ws-abc"
    assert json.loads(seen[3][1]) == {"deleteAll": True, "namespace": "ws-abc"}


def test_memory_namespace_defaults_to_default():
    assert Memory(BASE, httpx.Client()).namespace == "default"


# ---- boot id, gate, on_restored ----

def test_boot_id_is_per_instance(root):
    c1, a1, *_ = make(root)
    _, a2, *_ = make(root)
    assert a1.state.boot_id != a2.state.boot_id
    assert c1.get("/health").json()["boot"] == a1.state.boot_id


def test_gate_false_skips_passcode_and_caps(root):
    c, *_ = make(root, passcode="pw", gate=False)
    assert c.get("/status").status_code == 200  # no passcode needed
    big = c.post("/chat", content=b"{}", headers={"content-length": str(5 * 1024 * 1024),
                                                  "content-type": "application/json"})
    assert big.status_code != 413


def test_gate_true_still_locks(root):
    c, *_ = make(root, passcode="pw")
    assert c.get("/status").status_code == 401


def test_on_restored_called_after_successful_restore(root):
    called = []
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    app = create_app(root, deps, restore_delay=0, sync_on_start=False,
                     on_restored=lambda: called.append(list(sprite.restored)))
    c = TestClient(app)
    begin(root, deps, "upload", "Added 1"); commit(root)
    begin(root, deps, "sort", "Sorted"); commit(root)
    assert c.post("/travel", json={"pos": 0}).json()["moving"] is True
    end = time.time() + 3
    while not called and time.time() < end:
        time.sleep(0.02)
    assert called == [["v1"]]  # fired once the inner restore had finished


def test_on_restored_not_called_when_restore_fails(root):
    called = []
    deps = make_deps(sprite=FakeSprite(root))

    def boom(v):
        raise RuntimeError("no")

    deps.restore = boom
    app = create_app(root, deps, restore_delay=0, sync_on_start=False,
                     on_restored=lambda: called.append(1))
    c = TestClient(app)
    begin(root, deps, "upload", "a"); commit(root)
    c.post("/travel", json={"pos": 0})
    end = time.time() + 2
    while c.get("/status").json()["state"] != "error" and time.time() < end:
        time.sleep(0.02)
    assert called == []


# ---- shared limits ----

def test_shared_limits_share_one_budget(root, tmp_path, monkeypatch):
    from rewind import app as app_module
    monkeypatch.setattr(app_module, "RATE_LIMIT", 2)
    other = tmp_path / "other"
    other.mkdir()
    shared = Limits(clock=lambda: 1000.0)
    _, a1, d1, _ = make(root, limits=shared)
    _, a2, d2, _ = make(other, limits=shared)
    assert a1.state.limits is a2.state.limits is shared
    d1.run_claude("x")
    d2.run_claude("y")
    with pytest.raises(RateLimited):
        d1.run_claude("z")  # the second instance spent from the same hourly budget


def test_default_limits_are_not_shared(root, tmp_path, monkeypatch):
    from rewind import app as app_module
    monkeypatch.setattr(app_module, "RATE_LIMIT", 1)
    other = tmp_path / "other"
    other.mkdir()
    _, _, d1, _ = make(root)
    _, _, d2, _ = make(other)
    d1.run_claude("x")
    d2.run_claude("y")


def test_shared_action_cap(root, tmp_path, monkeypatch):
    from rewind import app as app_module
    monkeypatch.setattr(app_module, "ACTION_LIMIT", 1)
    other = tmp_path / "other"
    other.mkdir()
    shared = Limits()
    c1, *_ = make(root, limits=shared)
    c2, *_ = make(other, limits=shared)
    assert c1.post("/checkpoint", json={"name": "a"}).json()["kind"] == "checkpoint"
    assert "lot of changes" in c2.post("/checkpoint", json={"name": "b"}).json()["reply"]


# ---- workspace cap ----

def test_upload_beyond_file_cap_is_409(root):
    c, *_ = make(root)
    for i in range(58):
        (root / "filed/Bills" / f"f{i}.txt").write_text("x")
    (root / "inbox/a.txt").write_text("x")
    (root / "trash/e1").mkdir(parents=True)
    (root / "trash/e1/t.txt").write_text("x")  # trash counts: 60 now
    r = c.post("/upload", files=[("files", ("new.txt", b"y"))])
    assert r.status_code == 409 and r.json()["reply"] == FULL
    assert not (root / "inbox/new.txt").exists()


def test_upload_up_to_the_cap_is_fine(root):
    c, *_ = make(root)
    for i in range(58):
        (root / "filed/Bills" / f"f{i}.txt").write_text("x")
    r = c.post("/upload", files=[("files", ("a.txt", b"y")), ("files", ("b.txt", b"y"))])
    assert r.status_code == 200 and len(r.json()["saved"]) == 2  # exactly 60


def test_upload_beyond_byte_cap_is_409(root):
    c, *_ = make(root, max_workspace_bytes=100)
    (root / "inbox/a.bin").write_bytes(b"x" * 90)
    r = c.post("/upload", files=[("files", ("b.bin", b"y" * 11))])
    assert r.status_code == 409 and r.json()["reply"] == FULL


def test_default_caps():
    from rewind import app as app_module
    assert app_module.MAX_WORKSPACE_BYTES == 100 * 1024 * 1024
    assert app_module.MAX_WORKSPACE_FILES == 60


def test_samples_beyond_cap_are_409(root, tmp_path):
    s = tmp_path / "samples"
    s.mkdir()
    (s / "a.pdf").write_bytes(b"one")
    c, *_ = make(root, samples_dir=s, max_workspace_files=0)
    r = c.post("/load-samples")
    assert r.status_code == 409 and r.json()["reply"] == FULL


def test_emptying_the_trash_frees_room(root):
    c, *_ = make(root, max_workspace_files=1)
    (root / "filed/Bills/x.txt").write_text("x")
    assert c.post("/upload", files=[("files", ("n.txt", b"y"))]).status_code == 409
    c.post("/start-fresh", json={"confirm": True})
    assert c.post("/upload", files=[("files", ("n.txt", b"y"))]).status_code == 409  # trash counts
    assert c.post("/trash/empty", json={"confirm": True}).status_code == 200
    assert c.post("/upload", files=[("files", ("n.txt", b"y"))]).status_code == 200


# ---- start fresh ----

@pytest.mark.parametrize("msg", ["start fresh", "Start over", "clear my workspace",
                                 "clear everything", "clear all documents!", "  Clear workspace"])
def test_start_fresh_intent(msg):
    assert classify(msg) == "start_fresh"


@pytest.mark.parametrize("msg", ["clear the cache", "delete everything", "what is a fresh start?"])
def test_start_fresh_intent_not_greedy(msg):
    assert classify(msg) != "start_fresh"


def seeded(root):
    (root / "inbox/new.pdf").write_bytes(b"%PDF new")
    (root / "inbox/sub").mkdir()
    (root / "inbox/sub/deep.txt").write_text("deep")
    (root / "filed/Bills/x.pdf").write_bytes(b"%PDF x")
    save_manifest(root, {"doc-x": {"_id": "doc-x", "title": "X", "path": "filed/Bills/x.pdf"}})


def test_start_fresh_requires_confirm(root):
    seeded(root)
    c, *_ = make(root)
    assert c.post("/start-fresh", json={}).status_code == 400
    assert (root / "filed/Bills/x.pdf").exists()


def test_start_fresh_is_one_checkpointed_trash_action(root):
    seeded(root)
    c, app, deps, sprite = make(root)
    r = c.post("/start-fresh", json={"confirm": True})
    assert r.status_code == 200 and r.json()["kind"] == "trash"
    assert sprite.comments() == ["rw|trash|0|Started fresh"]
    evs = history.events(root)
    assert len(evs) == 1
    assert (evs[0]["actor"], evs[0]["kind"], evs[0]["label"]) == ("you", "trash", "Started fresh")
    assert len(evs[0]["changes"]) == 3
    assert not list((root / "inbox").rglob("*.*")) and not (root / "filed/Bills/x.pdf").exists()
    assert load_manifest(root) == {}
    tid = evs[0]["id"]
    assert (root / "trash" / tid / "inbox" / "new.pdf").is_file()
    assert (root / "trash" / tid / "inbox/sub/deep.txt").is_file()
    assert (root / "trash" / tid / "Bills/x.pdf").is_file()


def test_start_fresh_then_recover_puts_everything_back(root):
    seeded(root)
    c, *_ = make(root)
    c.post("/start-fresh", json={"confirm": True})
    items = c.get("/trash").json()["items"]
    assert {i["original"] for i in items} == {"inbox/new.pdf", "inbox/sub/deep.txt",
                                              "filed/Bills/x.pdf"}
    for i in items:
        assert c.post("/recover", json={"trash_path": i["trash_path"]}).status_code == 200
    assert (root / "inbox/new.pdf").read_bytes() == b"%PDF new"
    assert (root / "inbox/sub/deep.txt").read_text() == "deep"
    assert (root / "filed/Bills/x.pdf").read_bytes() == b"%PDF x"
    assert [r["path"] for r in load_manifest(root).values()] == ["filed/Bills/x.pdf"]


def test_start_fresh_on_empty_workspace_says_so(root):
    c, _, _, sprite = make(root)
    r = c.post("/start-fresh", json={"confirm": True}).json()
    assert r["kind"] == "error" and "nothing to clear" in r["reply"]
    assert sprite.comments() == []


def test_start_fresh_via_chat_asks_first(root):
    seeded(root)
    c, *_ = make(root)
    r = c.post("/chat", json={"message": "start fresh"}).json()
    assert r["kind"] == "confirm" and (root / "filed/Bills/x.pdf").exists()


def test_start_fresh_can_be_rewound(root):
    seeded(root)
    c, *_ = make(root)
    c.post("/start-fresh", json={"confirm": True})
    ev = history.events(root)[0]
    c.post("/revert", json={"event_id": ev["id"]})
    assert (root / "filed/Bills/x.pdf").exists() and (root / "inbox/new.pdf").exists()


def test_trash_paths_without_inbox_flag_still_refuses_inbox(root):
    seeded(root)
    deps = make_deps(sprite=FakeSprite(root))
    assert work.trash_paths(root, deps, ["inbox/new.pdf"], "you") == work.GONE
