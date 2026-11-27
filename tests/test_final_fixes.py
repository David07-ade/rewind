"""Final whole-branch review fixes: extraction amounts, purge copy, public-link throttles,
error-kind sentinels, filenames, near-duplicates."""
import json
import shutil
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind import app as app_module
from rewind import history, insights, work
from rewind.actions import begin
from rewind.app import create_app
from rewind.extract import extract
from rewind.limits import RateLimited
from rewind.state import save_manifest

GOOD = {"category": "Bills", "date": "2026-01-05", "party": "Acme Power",
        "title": "January bill", "amount": 82.5, "currency": "USD",
        "due_date": "2026-01-25", "summary": "Monthly power bill."}


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed/Bills", "filed/Receipts", "journal", "state"):
        (tmp_path / d).mkdir(parents=True)
    return tmp_path


def mk(root, **kw):
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    c = TestClient(create_app(root, deps, restore_delay=0, rollback_delay=0,
                              sync_on_start=False, **kw))
    return c, sprite, deps


def trashed(root, deps):
    (root / "filed/Bills/x.pdf").write_text("x")
    save_manifest(root, {"d": {"_id": "d", "title": "x", "path": "filed/Bills/x.pdf"}})
    work.trash_paths(root, deps, ["filed/Bills/x.pdf"], "you")


# 1. non-finite amounts
@pytest.mark.parametrize("raw", ['"NaN"', '"inf"', "1e999", "NaN", '"abc"', "[1]", '"-Infinity"'])
def test_bad_amount_is_dropped_not_the_extraction(raw):
    text = json.dumps(GOOD).replace("82.5", raw)
    info = extract(Path("/tmp/a.pdf"), run=lambda p: text)
    assert info is not None and info.amount is None
    assert info.party == "Acme Power" and info.title == "January bill"
    assert info.due_date == "2026-01-25"


# 2. purge honesty
def test_purge_reply_does_not_claim_permanent(root):
    c, _, deps = mk(root)
    trashed(root, deps)
    r = c.post("/trash/empty", json={"confirm": True}).json()
    assert r["reply"] == work.PURGE_REPLY
    assert "rewind the timeline to before this step" in r["reply"]
    assert "for good" not in r["reply"] and "permanent" not in r["reply"].lower()
    assert "can't be undone" not in c.post("/trash/empty", json={}).json()["reply"]


def test_ui_has_no_for_good_copy_or_purge_previews():
    js = (Path(app_module.__file__).parent / "static/app.js").read_text(encoding="utf-8")
    assert "deleted for good" not in js
    assert "you can still rewind the timeline to before this step" in js
    assert 'kind === "purge"' in js


# 3a. global cap on checkpoint-creating actions
def test_action_cap_120_per_hour(root):
    now = [1000.0]
    c, sprite, _ = mk(root, clock=lambda: now[0])
    for i in range(120):
        r = c.post("/checkpoint", json={"name": f"cp{i}"}).json()
        assert r["kind"] == "checkpoint", (i, r)
    r = c.post("/checkpoint", json={"name": "one-too-many"}).json()
    assert r["kind"] == "error"
    assert r["reply"] == "I've made a lot of changes this hour — give me a few minutes."
    before = len(sprite.comments())
    r = c.post("/upload", files=[("files", ("a.txt", b"1"))])
    assert r.status_code == 429 and r.json()["kind"] == "error"
    assert len(sprite.comments()) == before
    now[0] += 3601
    assert c.post("/checkpoint", json={"name": "later"}).json()["kind"] == "checkpoint"


def test_action_cap_does_not_block_travel_marks(root):
    now = [1000.0]
    c, sprite, deps = mk(root, clock=lambda: now[0])
    for i in range(120):
        c.post("/checkpoint", json={"name": f"cp{i}"})
    begin(root, deps, "mark", "Before restoring")  # must not raise


# 3b. claude concurrency
def test_claude_concurrency_cap(root):
    release = threading.Event()
    running = threading.Semaphore(0)
    deps = make_deps(sprite=FakeSprite(root))

    def slow(prompt, **kw):
        running.release()
        release.wait(5)
        return "ok"

    deps.run_claude = slow
    create_app(root, deps, restore_delay=0, sync_on_start=False)
    threads = [threading.Thread(target=lambda: deps.run_claude("x")) for _ in range(4)]
    for t in threads:
        t.start()
    for _ in range(4):
        assert running.acquire(timeout=5)
    with pytest.raises(RateLimited) as e:
        deps.run_claude("fifth")
    assert str(e.value) == "I'm busy thinking about other requests — try again in a moment."
    release.set()
    for t in threads:
        t.join()
    assert deps.run_claude("again") == "ok"  # released


def test_claude_busy_reply_through_chat(root):
    release = threading.Event()
    running = threading.Semaphore(0)
    deps = make_deps(sprite=FakeSprite(root))

    def slow(prompt, **kw):
        running.release()
        release.wait(5)
        return "ok"

    deps.run_claude = slow
    (root / "filed/lease").mkdir()
    (root / "filed/lease/a.pdf").write_text("x")
    c = TestClient(create_app(root, deps, restore_delay=0, sync_on_start=False))
    threads = [threading.Thread(target=lambda: deps.run_claude("x")) for _ in range(4)]
    for t in threads:
        t.start()
    for _ in range(4):
        assert running.acquire(timeout=5)
    r = c.post("/chat", json={"message": "when does my lease end?"}).json()
    release.set()
    for t in threads:
        t.join()
    assert r["reply"] == "I'm busy thinking about other requests — try again in a moment."


# 3c. body caps
def test_json_body_over_1mb_is_413(root):
    c, _, _ = mk(root)
    big = b'{"message": "' + b"a" * (1024 * 1024 + 10) + b'"}'
    r = c.post("/chat", content=big, headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_long_free_text_rejected(root):
    c, _, _ = mk(root)
    assert c.post("/chat", json={"message": "a" * 4001}).status_code == 422
    assert c.post("/edit", json={"path": "filed/a.md",
                                 "instruction": "a" * 4001}).status_code == 422
    assert c.post("/checkpoint", json={"name": "a" * 4001}).status_code == 422
    assert c.post("/upload", files=[("files", ("a.txt", b"1"))]).status_code == 200


# 4. sentinels are errors
def test_sentinel_replies_are_errors(root):
    c, _, _ = mk(root)
    r = c.post("/recover", json={"trash_path": "trash/e9/none.pdf"}).json()
    assert r["reply"] == work.NOT_IN_TRASH and r["kind"] == "error"
    r = c.post("/revert", json={"event_id": "nope"}).json()
    assert r["reply"] == history.NO_EVENT and r["kind"] == "error"


def test_revert_already_is_error(root):
    c, _, deps = mk(root)
    trashed(root, deps)
    ev = history.events(root)[-1]["id"]
    assert c.post("/revert", json={"event_id": ev}).json()["kind"] == "revert"
    r = c.post("/revert", json={"event_id": ev}).json()
    assert r["reply"] == history.ALREADY and r["kind"] == "error"


def test_all_changed_is_error(root):
    c, _, deps = mk(root)
    trashed(root, deps)
    ev = history.events(root)[-1]["id"]
    shutil.rmtree(root / "trash", ignore_errors=True)
    (root / "filed/Bills/x.pdf").write_text("changed")
    r = c.post("/revert", json={"event_id": ev}).json()
    assert r["reply"] == history.ALL_CHANGED and r["kind"] == "error"


# 5. filenames
def test_upload_strips_whitespace_in_names(root):
    c, _, _ = mk(root)
    r = c.post("/upload", files=[("files", ("  a.txt  ", b"1")), ("files", ("   ", b"2"))])
    assert r.json() == {"saved": ["a.txt"]}
    assert (root / "inbox/a.txt").exists()


# 6. near-dups need the same category
def test_bill_and_receipt_are_not_near_duplicates(root):
    for p in ("filed/Bills/bill.pdf", "filed/Receipts/pay.pdf"):
        (root / p).write_bytes(p.encode())

    def rec(i, p, cat, date):
        return {"_id": i, "title": i, "path": p, "party": "Northgrid Electric", "category": cat,
                "date": date, "due_date": None, "amount": "$86.40", "amount_value": 86.4,
                "currency": "USD", "text": "", "summary": ""}

    save_manifest(root, {"a": rec("a", "filed/Bills/bill.pdf", "Bills", "2026-11-01"),
                         "b": rec("b", "filed/Receipts/pay.pdf", "Receipts", "2026-11-03")})
    assert insights.duplicates(root) == []
