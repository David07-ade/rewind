import threading
import time
from datetime import date

import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind.app import create_app
from rewind.state import load_manifest, read_pos, save_manifest

MANIFEST = {
    "doc-a": {"_id": "doc-a", "title": "Cafe receipt", "path": "filed/Receipts/a.pdf"},
    "doc-x": {"_id": "doc-x", "title": "Electric bill", "due_date": "2026-12-09",
              "party": "Power Co", "path": "filed/Bills/x.pdf"},
}
PICK = '{"paths": ["filed/Receipts/a.pdf"]}'
EXPIRED = {"kind": "error", "reply": "That request expired — ask me again."}


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed/Receipts", "filed/Bills", "journal", "state"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "filed/Receipts/a.pdf").write_text("a")
    (tmp_path / "filed/Bills/x.pdf").write_text("x")
    save_manifest(tmp_path, dict(MANIFEST))
    return tmp_path


def client(root, run_claude, gate=None):
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    deps.run_claude = run_claude
    if gate is not None:
        deps.checkpoint = lambda c: (gate.wait(5), sprite.checkpoint(c))[1]
    app = create_app(root, deps, restore_delay=0, sync_on_start=False,
                     today=lambda: date(2026, 11, 25))
    return TestClient(app), sprite


def test_draft_chat(root):
    c, sprite = client(root, lambda p: "Dear Landlord")
    r = c.post("/chat", json={"message": "Draft a reminder letter"}).json()
    assert r["kind"] == "draft" and "Dear Landlord" in r["reply"]
    assert "/download?path=filed/Drafts/2026-11-25_draft-a-reminder-letter.md" in r["reply"]
    assert sprite.comments() == ["rw|draft|0|Drafted: Reminder letter"]


def test_draft_failure_clears_busy(root):
    def boom(p):
        raise RuntimeError("x")

    c, _ = client(root, boom)
    assert c.post("/chat", json={"message": "write a letter"}).json()["kind"] == "error"
    assert c.post("/chat", json={"message": "write a letter"}).json()["kind"] == "error"


def apply(c, token):
    return c.post("/apply", json={"token": token, "item_ids": "all"}).json()


def test_delete_proposes_then_apply_deletes(root):
    c, sprite = client(root, lambda p: PICK)
    r = c.post("/chat", json={"message": "delete the receipts"}).json()
    assert r["kind"] == "proposal"
    assert [i["path"] for i in r["proposal"]["items"]] == ["filed/Receipts/a.pdf"]
    assert "1 document" in r["reply"] and "filed/Receipts/a.pdf" in r["reply"]
    assert (root / "filed/Receipts/a.pdf").exists() and sprite.comments() == []
    done = apply(c, r["proposal"]["token"])
    assert done["kind"] == "applied"
    assert not (root / "filed/Receipts/a.pdf").exists()
    assert sprite.comments() == ["rw|trash|0|Moved 1 document to Trash"]
    assert "doc-a" not in load_manifest(root) and read_pos(root) == 1
    assert apply(c, r["proposal"]["token"]) == EXPIRED


def test_delete_nothing_picked(root):
    c, sprite = client(root, lambda p: "Sure! the receipts")
    r = c.post("/chat", json={"message": "delete the receipts"}).json()
    assert r["reply"] == "I couldn't tell which documents you mean — try naming them."
    assert "proposal" not in r and sprite.comments() == []


def test_apply_unknown_token(root):
    c, sprite = client(root, lambda p: PICK)
    assert apply(c, "nope") == EXPIRED
    assert sprite.comments() == []


def test_apply_expired_token(root, monkeypatch):
    from rewind import proposals
    c, sprite = client(root, lambda p: PICK)
    r = c.post("/chat", json={"message": "delete the receipts"}).json()
    real = time.time()
    monkeypatch.setattr(proposals.time, "time", lambda: real + 601)
    assert apply(c, r["proposal"]["token"]) == EXPIRED
    assert (root / "filed/Receipts/a.pdf").exists()


def test_apply_refused_while_busy_keeps_token(root):
    gate = threading.Event()
    c, sprite = client(root, lambda p: PICK, gate=gate)
    tok = c.post("/chat", json={"message": "delete the receipts"}).json()["proposal"]["token"]
    t = threading.Thread(target=lambda: c.post("/chat", json={"message": "write a letter"}))
    t.start()
    time.sleep(0.3)
    r = apply(c, tok)
    gate.set()
    t.join()
    assert r["kind"] == "busy" and (root / "filed/Receipts/a.pdf").exists()
    assert apply(c, tok)["kind"] == "applied"


def test_delete_chat_refused_while_busy(root):
    gate = threading.Event()
    c, _ = client(root, lambda p: PICK, gate=gate)
    t = threading.Thread(target=lambda: c.post("/chat", json={"message": "write a letter"}))
    t.start()
    time.sleep(0.3)
    r = c.post("/chat", json={"message": "delete the receipts"}).json()
    gate.set()
    t.join()
    assert r["kind"] == "busy"


def test_download_nul_byte_is_404(root):
    c, _ = client(root, lambda p: "")
    assert c.get("/download", params={"path": "filed/a\x00b"}).status_code == 404


def test_put_back_chat(root):
    c, sprite = client(root, lambda p: PICK)
    r = c.post("/chat", json={"message": "put the receipts back in the inbox"}).json()
    assert r["kind"] == "put_back" and "1 document" in r["reply"]
    assert (root / "inbox/a.pdf").exists()
    assert sprite.comments() == ["rw|restore-files|0|Put 1 document back in the inbox"]


def test_put_back_busy_and_clears(root):
    gate = threading.Event()
    c, _ = client(root, lambda p: PICK, gate=gate)
    t = threading.Thread(target=lambda: c.post("/chat", json={"message": "put the receipts back"}))
    t.start()
    time.sleep(0.3)
    r = c.post("/chat", json={"message": "make a calendar"}).json()
    assert r["kind"] == "busy"
    gate.set()
    t.join()
    assert c.post("/chat", json={"message": "make a calendar"}).json()["kind"] != "busy"


def test_history_chat(root):
    c, _ = client(root, lambda p: "Nothing much.")
    r = c.post("/chat", json={"message": "what did you change today?"}).json()
    assert r["kind"] == "answer"


READ_LIMIT = "Claude's usage limit is reached — try again later. It resets 7pm."
WRITE_LIMIT = "Claude's usage limit is reached, so I didn't change anything. It resets 7pm."


@pytest.mark.parametrize("message,expected", [
    ("draft a reminder letter", WRITE_LIMIT),
    ("delete the receipts", WRITE_LIMIT),
    ("put the receipts back in the inbox", WRITE_LIMIT),
    ("go back to before you sorted", READ_LIMIT),
    ("what's due", READ_LIMIT),
])
def test_claude_limit_paths_reply_with_limit_sentence(root, message, expected):
    from rewind.limits import ClaudeLimit

    def limit(p):
        raise ClaudeLimit("You've hit your limit · resets 7pm")

    c, sprite = client(root, limit)
    r = c.post("/chat", json={"message": message}).json()
    assert r == {"reply": expected, "kind": "error"}
    assert sprite.comments() == []
