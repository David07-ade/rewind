import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind import app as app_module
from rewind.actions import begin, commit
from rewind.app import create_app, create_single_app
from rewind.extract import DocInfo
from rewind.jobs import Deps
from rewind.state import read_pos


def wait_status(client, want, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        s = client.get("/status").json()
        if s["state"] == want:
            return s
        time.sleep(0.02)
    raise AssertionError(f"never reached {want}: {s}")


def approve(client):
    """Wait for the sort proposal, approve all of it, and return the final status."""
    s = wait_status(client, "proposal")
    r = client.post("/apply", json={"token": s["proposal"]["token"], "item_ids": "all"}).json()
    assert r["kind"] == "applied", r
    return wait_status(client, "done")


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed", "journal"):
        (tmp_path / d).mkdir()
    return tmp_path


def client_for(root, deps=None, delay=0, rollback_delay=0):
    return TestClient(create_app(root, deps or make_deps(), restore_delay=delay,
                                 rollback_delay=rollback_delay, sync_on_start=False))


def seed(root, deps):
    """An upload (v1, pos 0) then a sort (v2, pos 1); the disk ends at pos 2."""
    begin(root, deps, "upload", "Added 2 documents"); commit(root)
    begin(root, deps, "sort", "Sorted 2 documents"); commit(root)


def test_health(root):
    r = client_for(root).get("/health")
    assert r.status_code == 200
    boot = r.json()["boot"]
    assert r.json() == {"ok": True, "boot": boot} and len(boot) == 32
    assert client_for(root).get("/health").json()["boot"] != boot  # per instance, not per process


def test_index_served(root):
    r = client_for(root).get("/")
    assert r.status_code == 200 and "Rewind" in r.text


REQUIRED_IDS = ("drop", "tree", "log", "msg", "timeline", "undo", "redo", "start-fresh", "acct-btn")


def test_index_has_required_ids(root):
    html = client_for(root).get("/").text
    for i in REQUIRED_IDS:
        assert f'id="{i}"' in html, i


WORKSPACE_IDS = ("sidebar", "docs", "preview", "copilot", "msg", "history", "trash",
                 "undo", "redo")


def test_index_has_workspace_ids(root):
    c = client_for(root)
    html = c.get("/").text
    for i in WORKSPACE_IDS:
        assert f'id="{i}"' in html, i
    assert '/static/app.js' in html and '/static/app.css' in html
    js = c.get("/static/app.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    assert js.headers["cache-control"] == "no-cache"
    assert c.get("/static/app.css").status_code == 200


def test_static_files_behind_passcode(root):
    c = gated(root)
    assert c.get("/static/app.js").status_code == 401
    c.post("/login", data={"passcode": "open-sesame"}, follow_redirects=False)
    assert c.get("/static/app.js").status_code == 200


def test_upload_basename_only(root):
    c = client_for(root)
    r = c.post("/upload", files=[("files", ("../../evil.txt", b"x"))])
    assert r.json() == {"saved": ["evil.txt"]}
    assert (root / "inbox" / "evil.txt").read_bytes() == b"x"
    assert not (root.parent / "evil.txt").exists()


def test_upload_rejects_hidden_and_collides(root):
    c = client_for(root)
    r = c.post("/upload", files=[("files", (".secret", b"x")), ("files", ("a.txt", b"1"))])
    assert r.json() == {"saved": ["a.txt"]}
    r = c.post("/upload", files=[("files", ("a.txt", b"2"))])
    assert r.json() == {"saved": ["a-2.txt"]}
    assert (root / "inbox" / "a.txt").read_bytes() == b"1"


def test_files_listing(root):
    (root / "inbox" / "b.txt").write_text("b")
    (root / "inbox" / "a.txt").write_text("a")
    (root / "filed" / "lease").mkdir()
    (root / "filed" / "lease" / "x.pdf").write_text("x")
    (root / "filed" / "deadlines.md").write_text("d")
    j = client_for(root).get("/files").json()
    assert j == {"inbox": ["a.txt", "b.txt"], "filed": ["deadlines.md", "lease/x.pdf"]}


def test_chat_question(root):
    (root / "filed" / "lease").mkdir()
    (root / "filed" / "lease" / "a.pdf").write_text("x")
    r = client_for(root).post("/chat", json={"message": "When does my lease end?"}).json()
    assert r["kind"] == "answer" and "2027-01-31" in r["reply"]


def test_chat_job_started_and_done(root):
    (root / "inbox" / "a.pdf").write_text("a")
    (root / "inbox" / "b.pdf").write_text("b")
    c = client_for(root)
    assert {k: v for k, v in c.get("/status").json().items() if k != "activity"} == {
        "state": "idle", "reply": None, "memory": "ready", "events": []}
    r = c.post("/chat", json={"message": "Sort my inbox"}).json()
    assert r == {"reply": "Reading your documents — this takes a few seconds.",
                 "kind": "job_started"}
    s = approve(c)
    assert s["reply"] == ("Sorted 2 documents into folders. "
                          "Your deadline list is at filed/deadlines.md.")


def test_job_done_mentions_review(root):
    (root / "inbox" / "a.pdf").write_text("a")
    (root / "inbox" / "b.pdf").write_text("b")
    good = make_deps().extract
    c = client_for(root, make_deps(extract=lambda p: None if p.name == "a.pdf" else good(p)))
    c.post("/chat", json={"message": "organize"})
    s = approve(c)
    assert "Sorted 2 documents into folders. 1 need a human look." in s["reply"]


def test_job_all_unreadable_hints_at_sign_in(root):
    (root / "inbox" / "a.pdf").write_text("a")
    (root / "inbox" / "b.pdf").write_text("b")
    c = client_for(root, make_deps(extract=lambda p: None))
    c.post("/chat", json={"message": "organize"})
    s = wait_status(c, "error")
    assert s["reply"] == ("Claude couldn't read any documents — "
                          "is Claude Code signed in on the Sprite?")
    assert (root / "inbox" / "a.pdf").exists()  # nothing proposed, nothing moved


def _failing_apply(restored=None, sprite=None):
    """Deps whose sort reads fine but fails while filing (Pinecone is down)."""
    deps = make_deps(restored, sprite=sprite)

    def boom(records):
        raise RuntimeError("boom")

    deps.memory.upsert = boom
    return deps


def test_failed_job_reports_rolled_back_before_restore(root):
    (root / "inbox" / "a.pdf").write_text("a")
    restored = []
    sprite = FakeSprite()
    c = client_for(root, _failing_apply(restored, sprite), rollback_delay=0.5)
    c.post("/chat", json={"message": "sort"})
    token = wait_status(c, "proposal")["proposal"]["token"]
    r = c.post("/apply", json={"token": token, "item_ids": "all"}).json()
    assert r["kind"] == "error" and "rewound to snapshot v1" in r["reply"]
    s = wait_status(c, "rolled_back")
    assert "rewound to snapshot v1" in s["reply"]
    assert sprite.comments() == ["rw|sort|0|Sorted 1 document"]
    assert restored == []  # the status is visible before the restore fires
    end = time.time() + 5
    while not restored and time.time() < end:
        time.sleep(0.02)
    assert restored == ["v1"]
    assert read_pos(root) == 0  # a failed job never commits


def test_job_empty_inbox_is_error(root):
    c = client_for(root)
    c.post("/chat", json={"message": "file these"})
    s = wait_status(c, "error")
    assert "inbox is empty" in s["reply"]


def test_busy_rejects_job_and_undo_but_allows_questions(root):
    (root / "inbox" / "a.pdf").write_text("a")
    gate = threading.Event()
    deps = make_deps(extract=lambda p: (gate.wait(5), None)[1])
    c = client_for(root, deps)
    c.post("/chat", json={"message": "sort"})
    busy = {"reply": "I'm still sorting — give me a moment.", "kind": "busy"}
    assert c.post("/chat", json={"message": "sort again"}).json() == busy
    assert c.post("/chat", json={"message": "undo"}).json() == busy
    assert c.post("/chat", json={"message": "redo"}).json() == busy
    assert c.post("/chat", json={"message": "lease?"}).json()["kind"] == "answer"
    assert c.get("/status").json()["state"] == "running"
    gate.set()
    wait_status(c, "error")  # nothing readable: no proposal


def test_travel_rejected_while_job_running(root):
    (root / "inbox" / "a.pdf").write_text("a")
    gate = threading.Event()
    restored = []
    deps = make_deps(restored, extract=lambda p: (gate.wait(5), None)[1])
    seed(root, deps)
    c = client_for(root, deps)
    c.post("/chat", json={"message": "sort"})
    r = c.post("/travel", json={"pos": 0}).json()
    assert r == {"reply": "I'm still sorting — give me a moment.", "kind": "busy"}
    assert c.get("/status").json()["state"] == "running"
    gate.set()
    wait_status(c, "error")  # nothing readable: no proposal
    assert restored == []


def test_upload_rejected_while_travelling(root):
    deps = make_deps()
    seed(root, deps)
    c = client_for(root, deps, delay=30)  # restore never fires during the test
    assert c.post("/travel", json={"pos": 0}).json()["kind"] == "travel"
    assert c.get("/status").json()["state"] == "travelling"
    r = c.post("/upload", files=[("files", ("a.txt", b"1"))])
    assert r.status_code == 409
    assert r.json() == {"reply": "I'm still time-travelling — give me a moment.", "kind": "busy"}
    assert not (root / "inbox" / "a.txt").exists()


def test_upload_rejected_while_job_running(root):
    (root / "inbox" / "a.pdf").write_text("a")
    gate = threading.Event()
    c = client_for(root, make_deps(extract=lambda p: (gate.wait(5), None)[1]))
    c.post("/chat", json={"message": "sort"})
    r = c.post("/upload", files=[("files", ("b.txt", b"1"))])
    assert r.status_code == 409 and r.json()["reply"] == "I'm still sorting — give me a moment."
    gate.set()
    wait_status(c, "error")  # nothing readable: no proposal


def test_upload_checkpoints_then_commits(root):
    sprite = FakeSprite()
    c = client_for(root, make_deps(sprite=sprite))
    r = c.post("/upload", files=[("files", ("a.txt", b"1")), ("files", ("b.txt", b"2"))])
    assert r.json() == {"saved": ["a.txt", "b.txt"]}
    assert sprite.comments() == ["rw|upload|0|Added 2 documents"]
    assert read_pos(root) == 1
    c.post("/upload", files=[("files", ("c.txt", b"3"))])
    assert sprite.comments()[-1] == "rw|upload|1|Added 1 document"
    assert read_pos(root) == 2


def test_upload_of_nothing_takes_no_checkpoint(root):
    sprite = FakeSprite()
    c = client_for(root, make_deps(sprite=sprite))
    r = c.post("/upload", files=[("files", (".hidden", b"1"))])
    assert r.json() == {"saved": []}
    assert sprite.checkpoints == [] and read_pos(root) == 0


def test_timeline_endpoint_shape(root):
    deps = make_deps()
    seed(root, deps)
    j = client_for(root, deps).get("/timeline").json()
    assert j["current"] == 2
    assert [{k: p[k] for k in ("pos", "id", "action", "kind")} for p in j["points"]] == [
        {"pos": 0, "id": "v1", "action": "Added 2 documents", "kind": "upload"},
        {"pos": 1, "id": "v2", "action": "Sorted 2 documents", "kind": "sort"},
    ]
    assert all(p["time"].startswith("2026-11-25T10:00:00.") for p in j["points"])


def test_timeline_endpoint_when_listing_fails(root):
    deps = make_deps()
    seed(root, deps)

    def bad():
        raise RuntimeError("bad output")

    deps.list_checkpoints = bad
    r = client_for(root, deps).get("/timeline")
    assert r.status_code == 200 and r.json() == {"current": 2, "branch": 1, "points": []}


def test_travel_endpoint_restores_after_delay(root):
    restored = []
    deps = make_deps(restored)
    seed(root, deps)
    c = client_for(root, deps, delay=0.5)
    r = c.post("/travel", json={"pos": 0}).json()
    assert r == {"reply": "Going back to before “Added 2 documents”.", "kind": "travel",
                 "moving": True}
    assert restored == []
    end = time.time() + 5
    while not restored and time.time() < end:
        time.sleep(0.02)
    assert restored == ["v1"]


def test_travel_endpoint_noop_keeps_state(root):
    deps = make_deps()
    seed(root, deps)
    c = client_for(root, deps)
    r = c.post("/travel", json={"pos": 2}).json()
    assert r == {"reply": "We're already there.", "kind": "travel", "moving": False}
    r = c.post("/travel", json={"pos": 7}).json()
    assert r["reply"] == "That point isn't on the timeline." and r["moving"] is False
    assert c.get("/status").json()["state"] == "idle"


def test_undo_replies_then_restores_after_delay(root):
    restored = []
    for word in ("Undo that", "rewind", "put it back"):
        (root / "state" / "pos.json").unlink(missing_ok=True)
        deps = make_deps(restored)
        seed(root, deps)  # a fresh timeline each round: v1 upload, v2 sort
        c = client_for(root, deps)
        r = c.post("/chat", json={"message": word}).json()
        assert r["kind"] == "travel" and r["moving"] is True
        assert "Sorted 2 documents" in r["reply"]
    end = time.time() + 5
    while len(restored) < 3 and time.time() < end:
        time.sleep(0.02)
    assert restored == ["v2"] * 3


def test_redo_via_chat(root):
    sprite = FakeSprite(root)
    restored = sprite.restored
    deps = make_deps(sprite=sprite)
    seed(root, deps)
    c = client_for(root, deps)
    c.post("/chat", json={"message": "undo"})
    end = time.time() + 5
    while not restored and time.time() < end:
        time.sleep(0.02)
    assert read_pos(root) == 1
    c = client_for(root, deps)  # a restored Sprite is a fresh process
    r = c.post("/chat", json={"message": "go forward"}).json()
    assert r == {"reply": "Going forward to after “Sorted 2 documents”.", "kind": "travel",
                 "moving": True}
    end = time.time() + 5
    while len(restored) < 2 and time.time() < end:
        time.sleep(0.02)
    assert restored == ["v2", "v3"] and read_pos(root) == 2


def test_restore_is_delayed(root):
    restored = []
    deps = make_deps(restored)
    seed(root, deps)
    c = TestClient(create_app(root, deps, restore_delay=0.5, sync_on_start=False))
    c.post("/chat", json={"message": "undo"})
    assert restored == []
    time.sleep(1.0)
    assert restored == ["v2"]


def test_undo_with_nothing_to_undo(root):
    r = client_for(root).post("/chat", json={"message": "undo"}).json()
    assert r == {"reply": "Nothing to undo yet.", "kind": "travel", "moving": False}
    r = client_for(root).post("/chat", json={"message": "redo"}).json()
    assert r == {"reply": "Nothing to redo.", "kind": "travel", "moving": False}


def test_chat_routes_what_can_rewind_do_to_answer(root):
    restored = []
    deps = make_deps(restored)
    seed(root, deps)
    r = client_for(root, deps).post("/chat", json={"message": "What can Rewind do?"}).json()
    assert r["kind"] == "answer"
    assert restored == [] and read_pos(root) == 2


def test_undo_sets_travelling_and_blocks_jobs(root):
    deps = make_deps()
    seed(root, deps)
    (root / "inbox" / "a.pdf").write_text("a")
    c = client_for(root, deps, delay=30)  # restore never fires during the test
    assert c.post("/chat", json={"message": "undo"}).json()["kind"] == "travel"
    assert c.get("/status").json()["state"] == "travelling"
    busy = {"reply": "I'm still time-travelling — give me a moment.", "kind": "busy"}
    assert c.post("/chat", json={"message": "sort"}).json() == busy
    assert c.post("/chat", json={"message": "undo"}).json() == busy
    assert c.post("/travel", json={"pos": 0}).json() == busy
    assert c.post("/chat", json={"message": "lease?"}).json()["kind"] == "answer"


def test_nothing_to_undo_keeps_state(root):
    c = client_for(root)
    c.post("/chat", json={"message": "undo"})
    assert {k: v for k, v in c.get("/status").json().items() if k != "activity"} == {
        "state": "idle", "reply": None, "memory": "ready", "events": []}


def test_failed_restore_surfaces_error(root):
    deps = make_deps()
    seed(root, deps)

    def bad_restore(v):
        raise RuntimeError("no sprite-env here")

    deps.restore = bad_restore
    c = client_for(root, deps)
    c.post("/chat", json={"message": "undo"})
    s = wait_status(c, "error")
    assert "couldn't rewind to v2" in s["reply"]


def test_failed_mark_checkpoint_is_friendly_and_keeps_state(root):
    restored = []
    deps = make_deps(restored)
    seed(root, deps)

    def bad_checkpoint(comment):
        raise RuntimeError("sprite-env down")

    deps.checkpoint = bad_checkpoint
    c = client_for(root, deps)
    r = c.post("/chat", json={"message": "undo"}).json()
    assert r == {"reply": app_module.TRAVEL_ERROR, "kind": "error"}
    assert c.get("/status").json()["state"] == "idle" and restored == []


def test_chat_answer_error_is_friendly(root):
    deps = make_deps()

    def bad(prompt):
        raise RuntimeError("Not logged in")

    deps.run_claude = bad
    (root / "filed" / "lease").mkdir()
    (root / "filed" / "lease" / "a.pdf").write_text("x")
    r = client_for(root, deps).post("/chat", json={"message": "lease?"}).json()
    assert r == {"reply": "I couldn't answer that right now — try again in a moment.",
                 "kind": "error"}


def test_chat_search_error_is_friendly(root):
    deps = make_deps()

    def bad(q, k=5):
        raise RuntimeError("gateway down")

    deps.memory.search = bad
    r = client_for(root, deps).post("/chat", json={"message": "lease?"}).json()
    assert r["kind"] == "error"


def test_create_real_app_uses_rewind_data(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setenv("REWIND_DATA", str(data))
    app = create_single_app()
    assert all((data / d).is_dir() for d in ("inbox", "filed", "journal", "state"))
    assert TestClient(app).get("/files").json() == {"inbox": [], "filed": []}


def test_real_app_without_pinecone_url_reports_memory_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("REWIND_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("REWIND_PINECONE_URL", raising=False)
    with TestClient(create_single_app()) as c:
        assert _wait_memory(c, "error") == "error"
        assert c.get("/health").status_code == 200
    assert "REWIND_PINECONE_URL" in capsys.readouterr().err


def test_import_has_no_app_side_effect():
    assert not hasattr(app_module, "app")


def test_status_reports_memory_ready_after_boot_sync(root):
    with TestClient(create_app(root, make_deps())) as c:
        end = time.time() + 5
        while c.get("/status").json()["memory"] != "ready" and time.time() < end:
            time.sleep(0.02)
        assert c.get("/status").json()["memory"] == "ready"


def test_status_reports_memory_error_when_pinecone_down(root):
    deps = make_deps()

    def down():
        raise RuntimeError("pinecone down")

    deps.memory.delete_all = down
    with TestClient(create_app(root, deps)) as c:
        end = time.time() + 5
        while c.get("/status").json()["memory"] == "syncing" and time.time() < end:
            time.sleep(0.02)
        assert c.get("/status").json()["memory"] == "error"
        assert c.get("/health").status_code == 200


def test_question_while_syncing_gets_syncing_reply(root):
    deps = make_deps()
    gate = threading.Event()
    deps.memory.delete_all = gate.wait
    with TestClient(create_app(root, deps)) as c:
        assert c.get("/status").json()["memory"] == "syncing"
        r = c.post("/chat", json={"message": "when does my lease end?"}).json()
        assert r["reply"] == app_module.SYNCING
        gate.set()


def _wait_memory(c, want, timeout=5):
    end = time.time() + timeout
    while c.get("/status").json()["memory"] != want and time.time() < end:
        time.sleep(0.02)
    return c.get("/status").json()["memory"]


def test_question_when_memory_error_gets_friendly_reply(root):
    deps = make_deps()

    def down():
        raise RuntimeError("down")

    deps.memory.delete_all = down
    with TestClient(create_app(root, deps)) as c:
        assert _wait_memory(c, "error") == "error"
        r = c.post("/chat", json={"message": "when does my lease end?"}).json()
        assert r["kind"] == "error" and r["reply"] == app_module.ANSWER_ERROR


def test_question_in_error_retries_resync_once_and_recovers(root):
    deps = make_deps()
    runs = []
    gate = threading.Event()

    def flaky():
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError("down")
        gate.wait(5)

    deps.memory.delete_all = flaky
    with TestClient(create_app(root, deps)) as c:
        assert _wait_memory(c, "error") == "error"
        c.post("/chat", json={"message": "lease?"})
        assert c.get("/status").json()["memory"] == "syncing"
        r = c.post("/chat", json={"message": "lease?"}).json()
        assert r["reply"] == app_module.SYNCING
        assert len(runs) == 2  # no second retry while one is running
        gate.set()
        assert _wait_memory(c, "ready") == "ready"


def test_upload_when_checkpoint_fails_writes_nothing(root):
    deps = make_deps()

    def bad_checkpoint(comment):
        raise RuntimeError("sprite-env down")

    deps.checkpoint = bad_checkpoint
    c = client_for(root, deps)
    r = c.post("/upload", files=[("files", ("a.txt", b"1"))])
    assert r.status_code == 500 and r.json()["reply"] == app_module.UPLOAD_ERROR
    assert not (root / "inbox" / "a.txt").exists() and read_pos(root) == 0
    # the upload flag is cleared again, so the next upload is not refused as busy
    deps.checkpoint = FakeSprite().checkpoint
    assert c.post("/upload", files=[("files", ("a.txt", b"1"))]).json() == {"saved": ["a.txt"]}


# ---- Task 7: progress, passcode, rate limit, demo reset, upload limits ----

def test_status_carries_events(root):
    (root / "inbox" / "a.pdf").write_text("a")
    c = client_for(root)
    c.post("/chat", json={"message": "sort"})
    s = approve(c)
    stages = [(e["doc"], e["stage"]) for e in s["events"]]
    assert ("a.pdf", "reading") in stages and ("a.pdf", "filed") in stages
    (root / "inbox" / "b.pdf").write_text("b")
    c.post("/chat", json={"message": "sort"})
    s = approve(c)
    assert all(e["doc"] == "b.pdf" for e in s["events"])  # cleared at the new job's start


def gated(root, deps=None, passcode="open-sesame", **kw):
    return TestClient(create_app(root, deps or make_deps(), restore_delay=0, rollback_delay=0,
                                 sync_on_start=False, passcode=passcode, **kw),
                      base_url="https://testserver")


def test_passcode_gate(root):
    c = gated(root)
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = c.get("/files")
    assert r.status_code == 401 and r.json() == {"reply": "Locked — enter the passcode."}
    assert c.get("/health").status_code == 200
    assert c.get("/login").status_code == 200
    bad = c.post("/login", data={"passcode": "nope"}, follow_redirects=False)
    assert "Wrong passcode." in bad.text and "rw_pass" not in bad.headers.get("set-cookie", "")
    assert c.get("/files").status_code == 401
    for forged in ("deadbeef", "é-non-ascii"):
        r = c.get("/files", headers={"cookie": f"rw_pass={forged}".encode("utf-8")})
        assert r.status_code == 401
    assert c.post("/chat", json={"message": "hi"}).status_code == 401
    assert c.post("/reset-demo").status_code == 401
    ok = c.post("/login", data={"passcode": "open-sesame"}, follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/"
    assert "httponly" in ok.headers["set-cookie"].lower()
    assert "samesite=lax" in ok.headers["set-cookie"].lower()
    assert "secure" in ok.headers["set-cookie"].lower()
    assert c.get("/files").status_code == 200
    assert c.get("/", follow_redirects=False).status_code == 200


def test_no_passcode_means_open(root):
    c = client_for(root)
    assert c.get("/files").status_code == 200
    assert c.get("/", follow_redirects=False).status_code == 200


def test_rate_limit_blocks_question_after_60_calls(root):
    assert app_module.RATE_LIMIT == 60
    (root / "filed" / "lease").mkdir()
    (root / "filed" / "lease" / "a.pdf").write_text("x")
    now = [1000.0]
    c = TestClient(create_app(root, make_deps(), restore_delay=0, rollback_delay=0,
                              sync_on_start=False, clock=lambda: now[0]))
    for _ in range(60):
        r = c.post("/chat", json={"message": "when does my lease end?"}).json()
        assert r["reply"].startswith("Your lease ends")
    r = c.post("/chat", json={"message": "when does my lease end?"}).json()
    assert r["reply"] == "I've done a lot of thinking this hour — give me a few minutes."
    now[0] += 3601  # the window slides
    r = c.post("/chat", json={"message": "when does my lease end?"}).json()
    assert r["reply"].startswith("Your lease ends")


def test_rate_limited_sort_changes_nothing(root):
    restored = []
    now = [1000.0]
    deps = make_deps(restored)
    c = TestClient(create_app(root, deps, restore_delay=0, rollback_delay=0,
                              sync_on_start=False, clock=lambda: now[0]))
    for _ in range(60):
        deps.run_claude("x")
    (root / "inbox" / "a.pdf").write_text("a")
    c.post("/chat", json={"message": "sort"})
    s = wait_status(c, "error")
    assert s["reply"] == app_module.RATE_MSG
    assert restored == [] and (root / "inbox" / "a.pdf").exists()


def test_reset_demo_travels_to_demo_start(root):
    restored = []
    sprite = FakeSprite(root)
    deps = make_deps(restored, sprite=sprite)
    sprite.checkpoint("rewind: deployed")
    sprite.checkpoint("rw|demo-start|0|Demo start")
    begin(root, deps, "upload", "Added 2 documents"); commit(root)
    begin(root, deps, "sort", "Sorted 2 documents"); commit(root)
    c = client_for(root, deps)
    r = c.post("/reset-demo").json()
    assert r["kind"] == "travel" and r["moving"] is True
    end = time.time() + 5
    while not restored and time.time() < end:
        time.sleep(0.02)
    assert restored == ["v2"]  # the demo-start checkpoint
    assert sprite.comments()[-1].startswith("rw|mark|2|")  # where we were stays reachable


def test_reset_demo_without_demo_start(root):
    deps = make_deps()
    seed(root, deps)
    r = client_for(root, deps).post("/reset-demo").json()
    assert r["reply"] == "No demo starting point has been saved." and r["moving"] is False


def test_reset_demo_is_busy_locked(root):
    (root / "inbox" / "a.pdf").write_text("a")
    gate = threading.Event()
    deps = make_deps(extract=lambda p: gate.wait(5) and None)
    c = client_for(root, deps)
    c.post("/chat", json={"message": "sort"})
    r = c.post("/reset-demo").json()
    assert r["kind"] == "busy"
    gate.set()


def test_upload_skips_oversize_and_extra_files(root):
    c = client_for(root)
    files = [("files", ("big.bin", b"x" * (10 * 1024 * 1024 + 1)))]
    files += [("files", (f"f{i}.txt", b"1")) for i in range(21)]
    r = c.post("/upload", files=files).json()
    assert len(r["saved"]) == 20 and "big.bin" not in r["saved"]
    assert any(s.startswith("big.bin") for s in r["skipped"])
    assert any(s.startswith("f20.txt") for s in r["skipped"])
    assert len(r["skipped"]) == 2


def test_rollback_pending_is_busy(root):
    (root / "inbox" / "a.pdf").write_text("a")
    sprite = FakeSprite(root)
    c = client_for(root, _failing_apply(sprite=sprite), rollback_delay=0.6)
    c.post("/chat", json={"message": "sort"})
    token = wait_status(c, "proposal")["proposal"]["token"]
    c.post("/apply", json={"token": token, "item_ids": "all"})
    wait_status(c, "rolled_back")
    assert sprite.restored == []
    r = c.post("/upload", files=[("files", ("n.txt", b"1"))])
    assert r.status_code == 409 and r.json()["reply"] == app_module.BUSY_TRAVEL
    assert c.post("/travel", json={"pos": 0}).json()["kind"] == "busy"
    end = time.time() + 5
    while not sprite.restored and time.time() < end:
        time.sleep(0.02)
    time.sleep(0.1)
    assert c.post("/upload", files=[("files", ("n.txt", b"1"))]).status_code == 200


def test_timeline_listing_failure_on_travel_is_error_kind(root):
    deps = make_deps()

    def bad():
        raise RuntimeError("down")

    deps.list_checkpoints = bad
    r = client_for(root, deps).post("/travel", json={"pos": 0}).json()
    assert r["kind"] == "error" and r["moving"] is False
    assert client_for(root, deps).get("/status").json()["state"] == "idle"


def test_login_throttle_per_ip(root):
    now = [1000.0]
    c = gated(root, clock=lambda: now[0])
    for _ in range(5):
        assert c.post("/login", data={"passcode": "no"}).status_code == 401
    r = c.post("/login", data={"passcode": "open-sesame"})
    assert r.status_code == 429 and "Too many tries — wait a minute." in r.text
    # another client is unaffected, and a success does not count as a failure
    h = {"fly-client-ip": "9.9.9.9"}
    assert c.post("/login", data={"passcode": "open-sesame"}, headers=h,
                  follow_redirects=False).status_code == 303
    now[0] += 61
    assert c.post("/login", data={"passcode": "open-sesame"},
                  follow_redirects=False).status_code == 303


def test_login_throttle_prefers_fly_client_ip(root):
    c = gated(root, clock=lambda: 1000.0)
    for i in range(5):  # a changing X-Forwarded-For does not escape Fly-Client-IP
        h = {"fly-client-ip": "5.5.5.5", "x-forwarded-for": f"1.1.1.{i}, 10.0.0.{i}"}
        assert c.post("/login", data={"passcode": "no"}, headers=h).status_code == 401
    h = {"fly-client-ip": "5.5.5.5", "x-forwarded-for": "7.7.7.7"}
    assert c.post("/login", data={"passcode": "open-sesame"}, headers=h).status_code == 429
    h = {"fly-client-ip": "6.6.6.6"}
    assert c.post("/login", data={"passcode": "open-sesame"}, headers=h,
                  follow_redirects=False).status_code == 303


def test_login_throttle_uses_last_forwarded_entry(root):
    c = gated(root, clock=lambda: 1000.0)
    for i in range(5):  # a spoofed first entry does not escape: the proxy appends the real one
        h = {"x-forwarded-for": f"1.1.1.{i}, 10.0.0.1"}
        assert c.post("/login", data={"passcode": "no"}, headers=h).status_code == 401
    h = {"x-forwarded-for": "8.8.8.8, 10.0.0.1"}
    assert c.post("/login", data={"passcode": "open-sesame"}, headers=h).status_code == 429
    h = {"x-forwarded-for": "10.0.0.1, 10.0.0.2"}
    assert c.post("/login", data={"passcode": "open-sesame"}, headers=h,
                  follow_redirects=False).status_code == 303


def test_upload_rejected_early_when_content_length_huge(root):
    c = client_for(root)
    r = c.post("/upload", content=b"x", headers={"content-length": str(300 * 1024 * 1024),
                                                  "content-type": "multipart/form-data; boundary=x"})
    assert r.status_code == 413


def test_claude_limit_sort_changes_nothing_with_limit_message(root):
    from rewind.limits import ClaudeLimit
    (root / "inbox" / "a.pdf").write_text("a")
    restored = []

    def limit(p):
        raise ClaudeLimit("You've hit your 5-hour limit · resets 7:10pm (UTC)")

    c = client_for(root, make_deps(restored, extract=limit), rollback_delay=0)
    c.post("/chat", json={"message": "sort"})
    s = wait_status(c, "error")
    assert s["reply"] == ("Claude's usage limit is reached, so I didn't change anything."
                          " It resets 7:10pm (UTC).")
    assert restored == []  # reading changes nothing, so there is nothing to roll back


def test_claude_limit_sort_without_reset_time(root):
    from rewind.limits import ClaudeLimit
    (root / "inbox" / "a.pdf").write_text("a")

    def limit(p):
        raise ClaudeLimit("usage limit reached")

    c = client_for(root, make_deps(extract=limit), rollback_delay=0)
    c.post("/chat", json={"message": "sort"})
    s = wait_status(c, "error")
    assert s["reply"] == "Claude's usage limit is reached, so I didn't change anything."


def test_claude_limit_question_gets_limit_reply(root):
    from rewind.limits import ClaudeLimit
    deps = make_deps()

    def bad(prompt):
        raise ClaudeLimit("You've hit your 5-hour limit · resets 7:10pm (UTC)")

    deps.run_claude = bad
    (root / "filed" / "lease").mkdir()
    (root / "filed" / "lease" / "a.pdf").write_text("x")
    r = client_for(root, deps).post("/chat", json={"message": "lease?"}).json()
    assert r == {"reply": "Claude's usage limit is reached — try again later."
                          " It resets 7:10pm (UTC).", "kind": "error"}


def _syncing_client(root):
    deps = make_deps()
    gate = threading.Event()
    deps.memory.delete_all = lambda: gate.wait(5)
    return deps, gate, TestClient(create_app(root, deps, restore_delay=0, rollback_delay=0))


@pytest.mark.parametrize("msg", ["sort my documents", "delete the receipts",
                                 "put the receipts back in the inbox"])
def test_pinecone_actions_refused_while_syncing(root, msg):
    (root / "inbox" / "a.pdf").write_text("a")
    deps, gate, client = _syncing_client(root)
    with client as c:
        assert c.get("/status").json()["memory"] == "syncing"
        r = c.post("/chat", json={"message": msg}).json()
        assert r == {"reply": app_module.SYNCING, "kind": "syncing"}
        assert c.get("/status").json()["state"] == "idle"
        assert (root / "inbox" / "a.pdf").exists()
        gate.set()


def test_apply_refused_while_syncing_keeps_token(root):
    (root / "filed" / "Receipts").mkdir()
    (root / "filed" / "Receipts" / "r.pdf").write_text("r")
    deps, gate, client = _syncing_client(root)
    deps.run_claude = lambda p: '{"paths": ["filed/Receipts/r.pdf"]}'
    with client as c:
        gate.set()
        assert _wait_memory(c, "ready") == "ready"
        r = c.post("/chat", json={"message": "delete the receipts"}).json()
        token = r["proposal"]["token"]
        c.app.state.memory_state["value"] = "syncing"  # e.g. a retried resync is running
        body = {"token": token, "item_ids": "all"}
        r = c.post("/apply", json=body).json()
        assert r == {"reply": app_module.SYNCING, "kind": "syncing"}
        assert (root / "filed" / "Receipts" / "r.pdf").exists()
        c.app.state.memory_state["value"] = "ready"
        assert c.post("/apply", json=body).json()["kind"] == "applied"
        assert not (root / "filed" / "Receipts" / "r.pdf").exists()


def test_upload_still_works_while_syncing(root):
    deps, gate, client = _syncing_client(root)
    with client as c:
        assert c.post("/upload", files=[("files", ("n.txt", b"1"))]).status_code == 200
        gate.set()


def test_login_throttle_prunes_empty_entries(root):
    now = [1000.0]
    c = gated(root, clock=lambda: now[0])
    for i in range(3):
        c.post("/login", data={"passcode": "no"}, headers={"fly-client-ip": f"1.1.1.{i}"})
    assert len(c.app.state.login_failures) == 3
    now[0] += 61
    c.post("/login", data={"passcode": "no"}, headers={"fly-client-ip": "2.2.2.2"})
    assert list(c.app.state.login_failures) == ["2.2.2.2"]
    now[0] += 61
    c.post("/login", data={"passcode": "open-sesame"}, headers={"fly-client-ip": "3.3.3.3"},
           follow_redirects=False)
    assert c.app.state.login_failures == {}


def test_travel_with_stale_id_is_refused(root):
    deps = make_deps()
    seed(root, deps)
    points = client_for(root, deps).get("/timeline").json()["points"]
    good = next(p["id"] for p in points if p["pos"] == 0)
    c = client_for(root, deps)
    before = len(deps.list_checkpoints())
    r = c.post("/travel", json={"pos": 0, "id": "v999"}).json()
    assert r == {"reply": "That point has changed — ask me again.", "kind": "travel",
                 "moving": False}
    assert len(deps.list_checkpoints()) == before  # no mark taken
    r = c.post("/travel", json={"pos": 0, "id": good}).json()
    assert r["moving"] is True


def _hold(fn, n, started, release):
    """Start n threads that each sit inside fn(...) until `release` is set."""
    ts = [threading.Thread(target=lambda: fn("x")) for _ in range(n)]
    for t in ts:
        t.start()
    assert all(started.acquire(timeout=5) for _ in range(n))
    return ts


def test_chat_holding_claude_slots_does_not_fail_a_sort(root):
    for n in "abcd":
        (root / "inbox" / f"{n}.pdf").write_text(n)
    started, release = threading.Semaphore(0), threading.Event()

    def slow(p):
        started.release()
        release.wait(10)
        return "ok"
    deps = make_deps()
    deps.run_claude = slow
    c = client_for(root, deps)
    ts = _hold(deps.run_claude, app_module.CLAUDE_SLOTS, started, release)
    try:
        c.post("/chat", json={"message": "organize"})
        s = wait_status(c, "proposal")
        assert s["proposal"]
    finally:
        release.set()
        for t in ts:
            t.join()


def test_busy_extract_slots_do_not_block_chat(root):
    started, release = threading.Semaphore(0), threading.Event()

    def slow(p):
        started.release()
        release.wait(10)
    (root / "filed" / "lease").mkdir()
    (root / "filed" / "lease" / "a.pdf").write_text("x")
    deps = make_deps(extract=slow)
    c = client_for(root, deps)
    ts = _hold(deps.extract, 4, started, release)
    try:
        r = c.post("/chat", json={"message": "when does my lease end?"}).json()
        assert r["reply"].startswith("Your lease ends")
    finally:
        release.set()
        for t in ts:
            t.join()


def test_refused_busy_call_does_not_spend_hourly_budget(root):
    from rewind.limits import RATE_MSG, RateLimited
    started, release = threading.Semaphore(0), threading.Event()

    def slow(p):
        started.release()
        if p == "x":
            release.wait(10)
        return "ok"
    deps = make_deps()
    deps.run_claude = slow
    create_app(root, deps, sync_on_start=False, clock=lambda: 1000.0)
    ts = _hold(deps.run_claude, app_module.CLAUDE_SLOTS, started, release)
    for _ in range(app_module.RATE_LIMIT):  # all refused as busy
        with pytest.raises(RateLimited) as e:
            deps.run_claude("y")
        assert e.value.args[0] != RATE_MSG
    release.set()
    for t in ts:
        t.join()
    for _ in range(app_module.RATE_LIMIT - app_module.CLAUDE_SLOTS):
        deps.run_claude("y")
    with pytest.raises(RateLimited) as e:
        deps.run_claude("y")
    assert e.value.args[0] == RATE_MSG


def test_revert_is_exempt_from_the_action_cap(root, monkeypatch):
    from rewind.limits import ActionCapped
    monkeypatch.setattr(app_module, "ACTION_LIMIT", 1)
    deps = make_deps()
    create_app(root, deps, sync_on_start=False)
    begin(root, deps, "upload", "Added 1 document")
    with pytest.raises(ActionCapped):
        begin(root, deps, "sort", "Sorted")
    begin(root, deps, "revert", "Undid it")
