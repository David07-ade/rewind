"""Final whole-branch review fixes."""
import time

import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind.app import create_app
from rewind.limits import RateLimited


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed", "journal", "state"):
        (tmp_path / d).mkdir()
    return tmp_path


def make(root, **kw):
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    kw.setdefault("sync_on_start", False)
    kw.setdefault("restore_delay", 0)
    app = create_app(root, deps, **kw)
    return TestClient(app), app, deps, sprite


def chat(c, msg):
    return c.post("/chat", json={"message": msg}).json()


# ---- 4: activity ids unique across engines ----

def test_activity_ids_do_not_restart_per_engine(root):
    c1, *_ = make(root)
    id1 = c1.get("/status").json()["activity"]["id"]
    time.sleep(0.002)
    c2, *_ = make(root)
    id2 = c2.get("/status").json()["activity"]["id"]
    assert id1 > 0 and id2 > id1


# ---- 3: summarise reads emit feed steps ----

def test_summarise_inbox_read_feeds_activity(root):
    (root / "inbox" / "a.txt").write_text("hello")
    c, *_ = make(root)
    r = chat(c, "summarise my documents")
    assert r["kind"] == "answer"
    act = c.get("/status").json()["activity"]
    assert act["op"] == "Reading your documents" and act["state"] == "done"
    stages = [s["stage"] for s in act["steps"]]
    assert "read" in stages and "extract" in stages and stages[-1] == "done"


# ---- 5: over budget, space-freeing actions still work ----

def test_purge_and_start_fresh_work_over_budget(tmp_path):
    from test_tenancy import make_tenant, visit, ws_of, _upload
    app, _, _ = make_tenant(tmp_path, disk_budget=10_000_000)
    a = visit(app)
    _upload(a, "a.txt", b"x" * 500)
    r = a.post("/start-fresh", json={"confirm": True})
    assert r.status_code == 200 and r.json()["kind"] != "error", r.text
    app.state.registry.disk_budget = 1  # now hopelessly over budget
    r = a.post("/trash/empty", json={"confirm": True})
    assert r.status_code == 200 and r.json()["kind"] != "error", r.text
    # an ordinary checkpointing action is still refused, with the new advice
    r = a.post("/chat", json={"message": "save a checkpoint called before"}).json()
    assert r["kind"] == "error" and r["reply"].startswith("Your workspace has reached its storage limit")


# ---- 6: cross-site search answers ----

def test_cross_site_search_answer_refused(root):
    c, _, deps, _ = make(root)
    calls = []
    deps.run_claude = lambda p, **k: calls.append(p) or "An answer."
    r = c.get("/search?q=lease&answer=1", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 200
    assert isinstance(r.json(), list)  # results only, no answer
    assert calls == []
    r = c.get("/search?q=lease&answer=1", headers={"Sec-Fetch-Site": "same-origin"})
    assert isinstance(r.json(), dict) and "answer" in r.json()


# ---- 7: framing headers ----

def test_index_denies_framing_preview_allows_same_origin(root):
    c, *_ = make(root)
    h = c.get("/").headers
    assert h["x-frame-options"] == "DENY"
    assert h["content-security-policy"] == "frame-ancestors 'none'"
    (root / "filed" / "a.txt").write_text("hi")
    for path in ("/preview?path=filed/a.txt",):
        csp = c.get(path).headers["content-security-policy"]
        assert "frame-ancestors 'self'" in csp
        assert "x-frame-options" not in c.get(path).headers


# ---- 1: search answers while memory resyncs ----

class GateMemory:
    """delete_all blocks until released (the boot resync); search returns hits only once told."""
    def __init__(self):
        import threading
        self.release = threading.Event()
        self.hits = []
        self.resyncs = 0

    def delete_all(self):
        self.release.wait(5)
        self.resyncs += 1

    def upsert(self, records):
        pass

    def delete(self, ids):
        pass

    def search(self, q, k=5):
        return list(self.hits)


def _wait(pred, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_search_answer_while_syncing_is_uncached_info_then_real(root):
    (root / "filed" / "lease").mkdir()
    (root / "filed" / "lease" / "a.pdf").write_bytes(b"x")
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    mem = deps.memory = GateMemory()
    claude = []
    deps.run_claude = lambda p, **k: claude.append(p) or "Your lease ends 2027-01-31.\nUSED: [filed/lease/a.pdf]"
    app = create_app(root, deps, sync_on_start=True, restore_delay=0)
    with TestClient(app) as c:  # lifespan starts the boot resync
        r = c.get("/search?q=when does my lease end&answer=1").json()
        assert r["answer"]["kind"] == "info" and "getting your workspace ready" in r["answer"]["reply"]
        assert claude == []
        mem.release.set()
        assert _wait(lambda: app.state.memory_state["value"] == "ready")
        # memory ready but still no hits: an honest "nothing found" reply that is NOT cached
        r = c.get("/search?q=when does my lease end&answer=1").json()
        assert r["answer"]["sources"] == [] and r["answer"]["kind"] == "answer"
        mem.hits = [{"path": "filed/lease/a.pdf", "text": "Lease ends 2027-01-31"}]
        r = c.get("/search?q=when does my lease end&answer=1").json()
        assert r["answer"]["sources"] == ["filed/lease/a.pdf"] and "2027" in r["answer"]["reply"]


# ---- 9: two engines of one workspace never interleave resyncs ----

def test_older_engine_resync_aborts_when_newer_starts(root):
    import threading
    from rewind.state import ResyncGuard, save_manifest
    save_manifest(root, {"d1": {"_id": "d1", "path": "filed/a.txt", "text": "a"}})
    log, lk = [], threading.Lock()

    class Mem:
        def __init__(self, tag, block=None):
            self.tag, self.block = tag, block

        def delete_all(self):
            with lk:
                log.append((self.tag, "delete_all"))
            if self.block:
                self.block.wait(5)

        def upsert(self, records):
            with lk:
                log.append((self.tag, "upsert"))

        def search(self, q, k=5):
            return []

    guard = ResyncGuard()
    gate = threading.Event()
    d1 = make_deps(sprite=FakeSprite(root))
    d1.memory = Mem("old", gate)
    a1 = create_app(root, d1, sync_on_start=True, resync_guard=guard)
    d2 = make_deps(sprite=FakeSprite(root))
    d2.memory = Mem("new")
    with TestClient(a1):
        assert _wait(lambda: ("old", "delete_all") in log)
        a2 = create_app(root, d2, sync_on_start=True, resync_guard=guard)  # a recycle
        with TestClient(a2):
            time.sleep(0.1)
            assert ("new", "delete_all") not in log  # waits for the older resync to finish
            gate.set()
            assert _wait(lambda: a2.state.memory_state["value"] == "ready")
    assert log == [("old", "delete_all"), ("new", "delete_all"), ("new", "upsert")]


# ---- 2: Claude budget ----

def _tenant_with_counter(tmp_path, samples, **kw):
    from rewind.extract import DocInfo
    from rewind.tenancy import create_tenant_app, local_deps
    from test_tenancy import NsMemory, SECRET
    calls = []
    info = DocInfo(title="Lease", party="Acme", category="lease", date="2026-01-01",
                   amount=None, currency=None, due_date=None, summary="A lease.")
    data = tmp_path / "data"

    def factory(ws_id):
        def extract(p):
            calls.append(p.name)
            return info
        return local_deps(data, ws_id, extract=extract, run_claude=lambda p, **k: "An overview.",
                          memory=NsMemory(f"ws-{ws_id}"))

    engine = {"sync_on_start": False, "restore_delay": 0, "samples_dir": samples}
    app = create_tenant_app(data, factory, secret=SECRET, engine_kw=engine, **kw)
    return app, calls, data


def test_sample_extractions_shared_across_workspaces_but_uploads_are_not(tmp_path):
    from test_tenancy import visit
    samples = tmp_path / "samples"
    samples.mkdir()
    (samples / "one.txt").write_text("sample one")
    (samples / "two.txt").write_text("sample two")
    app, calls, data = _tenant_with_counter(tmp_path, samples)
    a, b = visit(app, "1.1.1.1"), visit(app, "2.2.2.2")
    for c in (a, b):
        assert c.post("/load-samples").status_code == 200
    assert a.post("/chat", json={"message": "summarise my documents"}).json()["kind"] == "answer"
    first = len(calls)
    assert first == 2
    assert b.post("/chat", json={"message": "summarise my documents"}).json()["kind"] == "answer"
    assert len(calls) == first  # the second workspace made 0 extract calls
    # a visitor's own upload is never shared: both workspaces extract it themselves
    for c in (a, b):
        c.post("/upload", files=[("files", ("mine.txt", b"private bytes"))])
        c.post("/chat", json={"message": "summarise my documents"})
    assert calls.count("mine.txt") == 2
    import json
    shared = json.loads((data / "shared" / "extract_cache.json").read_text())
    import hashlib
    assert hashlib.sha256(b"private bytes").hexdigest() not in shared and len(shared) == 2


def test_per_workspace_hourly_claude_cap(tmp_path):
    from rewind.app import Limits
    from test_tenancy import visit, ws_of
    now = [1000.0]
    limits = Limits(clock=lambda: now[0], ws_limit=3)
    app, _, _ = _tenant_with_counter(tmp_path, None, limits=limits, clock=lambda: now[0])
    a, b = visit(app, "1.1.1.1"), visit(app, "2.2.2.2")
    reg = app.state.registry
    ia, ib = reg.acquire(ws_of(a)), reg.acquire(ws_of(b))
    for _ in range(3):
        ia.deps.run_claude("hi")
    with pytest.raises(RateLimited, match="share of thinking"):
        ia.deps.run_claude("hi")
    assert ib.deps.run_claude("hi") == "An overview."  # another workspace is unaffected
    now[0] += 3601
    assert ia.deps.run_claude("hi") == "An overview."


def test_default_per_workspace_cap_is_40():
    from rewind.app import Limits
    assert Limits().ws_limit == 40
