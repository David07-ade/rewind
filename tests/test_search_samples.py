import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind import history
from rewind.app import create_app
from rewind.limits import ClaudeLimit
from rewind.state import save_manifest


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed/lease", "journal", "state"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "filed/lease/a.pdf").write_text("lease")
    save_manifest(tmp_path, {"doc-a": {"_id": "doc-a", "title": "Lease", "category": "lease",
                                       "path": "filed/lease/a.pdf", "text": "Lease ends"}})
    return tmp_path


def make(root, samples=None, run_claude=None):
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    if run_claude:
        deps.run_claude = run_claude
    app = create_app(root, deps, restore_delay=0, rollback_delay=0, sync_on_start=False,
                     samples_dir=samples)
    return TestClient(app), sprite, deps


def test_search_plain_unchanged_list(root):
    calls = []
    c, _, _ = make(root, run_claude=lambda p: calls.append(p) or "x")
    r = c.get("/search", params={"q": "lease"})
    assert isinstance(r.json(), list) and calls == []


def test_search_answer(root):
    c, _, _ = make(root, run_claude=lambda p: "It ends 2027-01-31.\nUSED: [filed/lease/a.pdf]")
    r = c.get("/search", params={"q": "when does my lease end", "answer": 1}).json()
    assert isinstance(r["results"], list)
    assert r["answer"]["reply"] == "It ends 2027-01-31."
    assert r["answer"]["sources"] == ["filed/lease/a.pdf"] and r["answer"]["kind"] == "answer"


def test_search_answer_short_query_and_no_flag(root):
    calls = []
    c, _, _ = make(root, run_claude=lambda p: calls.append(p) or "x")
    for q in ("ab", "  a "):
        r = c.get("/search", params={"q": q, "answer": 1}).json()
        assert r["answer"] is None and isinstance(r["results"], list)
    assert calls == []


def test_search_answer_limit_is_error_reply(root):
    def limit(p):
        raise ClaudeLimit("You've hit your limit · resets 7pm")
    c, _, _ = make(root, run_claude=limit)
    a = c.get("/search", params={"q": "lease end date", "answer": 1}).json()["answer"]
    assert a["kind"] == "error" and "limit" in a["reply"].lower() and a["sources"] == []


def test_search_answer_other_failure(root):
    def boom(p):
        raise RuntimeError("x")
    c, _, _ = make(root, run_claude=boom)
    a = c.get("/search", params={"q": "lease end date", "answer": 1}).json()["answer"]
    assert a["kind"] == "error"


# ---- remove-samples ----

def setup_samples(tmp_path):
    s = tmp_path / "samples"
    s.mkdir()
    (s / "a.txt").write_bytes(b"sample one")
    (s / "b.txt").write_bytes(b"sample two")
    return s


def test_remove_samples_leaves_real_documents(root, tmp_path):
    s = setup_samples(tmp_path)
    (root / "inbox/a.txt").write_bytes(b"sample one")            # inbox copy
    (root / "filed/lease/renamed-b.txt").write_bytes(b"sample two")  # filed + renamed copy
    (root / "inbox/mine.txt").write_bytes(b"my own thing")
    c, sprite, _ = make(root, samples=s)
    r = c.post("/remove-samples")
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "trash" and "2 sample documents" in body["reply"]
    assert not (root / "inbox/a.txt").exists() and not (root / "filed/lease/renamed-b.txt").exists()
    assert (root / "inbox/mine.txt").read_bytes() == b"my own thing"
    assert (root / "filed/lease/a.pdf").exists()
    assert sprite.comments() == ["rw|trash|0|Removed the sample documents"]
    evs = history.events(root)
    assert len(evs) == 1 and evs[0]["label"] == "Removed the sample documents"
    # reversible
    assert c.post("/revert", json={"event_id": evs[0]["id"]}).status_code == 200
    assert (root / "inbox/a.txt").read_bytes() == b"sample one"


def test_remove_samples_none_present(root, tmp_path):
    s = setup_samples(tmp_path)
    (root / "inbox/mine.txt").write_bytes(b"mine")
    c, sprite, _ = make(root, samples=s)
    r = c.post("/remove-samples")
    assert r.status_code == 200
    assert r.json() == {"reply": "There are no sample documents to remove.", "kind": "info"}
    assert sprite.comments() == [] and (root / "inbox/mine.txt").exists()


def test_remove_samples_no_samples_dir(root, tmp_path):
    c, _, _ = make(root, samples=tmp_path / "missing")
    assert c.post("/remove-samples").json()["reply"] == "There are no sample documents to remove."


def test_reset_demo_never_deletes(root):
    (root / "inbox/keep.txt").write_bytes(b"keep")
    c, _, _ = make(root)
    c.post("/reset-demo")
    assert (root / "inbox/keep.txt").exists() and (root / "filed/lease/a.pdf").exists()


def test_search_answer_three_char_boundary(root):
    calls = []
    c, _, _ = make(root, run_claude=lambda p: calls.append(p) or "ok")
    assert c.get("/search", params={"q": "ab ", "answer": 1}).json()["answer"] is None
    assert c.get("/search", params={"q": "abc", "answer": 1}).json()["answer"] is not None
    assert len(calls) == 1


def test_search_answer_cache(root):
    calls = []
    c, _, _ = make(root, run_claude=lambda p: calls.append(p) or "It ends.")
    q = {"q": "When does my lease end", "answer": 1}
    c.get("/search", params=q)
    c.get("/search", params={**q, "q": "  when does  my LEASE end "})
    assert len(calls) == 1  # normalised question, same manifest
    save_manifest(root, {"doc-a": {"_id": "doc-a", "title": "Lease 2", "path": "filed/lease/a.pdf"}})
    c.get("/search", params=q)
    assert len(calls) == 2  # manifest changed


def test_answer_cache_lru_and_ttl():
    from rewind.workspace import AnswerCache
    now = [0.0]
    ac = AnswerCache(clock=lambda: now[0])
    for i in range(17):
        ac.put(i, {"n": i})
    assert ac.get(0) is None and ac.get(16) == {"n": 16}
    now[0] = 601
    assert ac.get(16) is None
