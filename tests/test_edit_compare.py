import hashlib
import json
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind import history, workspace
from rewind.app import create_app
from rewind.intents import classify
from rewind.state import load_manifest, save_manifest

LETTER = "Dear landlord,\nI am writing about the rent.\nThanks,\nAlex\n"
SHORTER = "Dear landlord,\nAbout the rent.\nThanks,\nAlex\n"


def pid(path):
    return "doc-" + hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]


class Memory:
    def __init__(self):
        self.upserts = []

    def upsert(self, records):
        self.upserts += [dict(r) for r in records]

    def delete(self, ids):
        pass

    def delete_all(self):
        pass

    def search(self, q, k=5):
        return []


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed/Letters", "filed/Contracts", "journal", "state"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "filed/Letters/note.md").write_text(LETTER, encoding="utf-8")
    (tmp_path / "filed/Letters/other.md").write_text("Hello\n", encoding="utf-8")
    (tmp_path / "filed/Contracts/lease.pdf").write_bytes(b"%PDF-1.4 lease 1450")
    (tmp_path / "filed/Contracts/renewal.pdf").write_bytes(b"%PDF-1.4 lease 1520")
    rec = {"_id": pid("filed/Letters/note.md"), "path": "filed/Letters/note.md",
           "title": "Note to landlord", "text": "old text"}
    save_manifest(tmp_path, {rec["_id"]: rec})
    return tmp_path


def client(root, reply):
    deps = make_deps(sprite=FakeSprite(root))
    deps.memory = Memory()
    deps.run_claude = reply
    app = create_app(root, deps, restore_delay=0, rollback_delay=0, sync_on_start=False,
                     today=lambda: date(2026, 11, 26))
    return TestClient(app), deps


def edit_reply(prompt, read_dir=None):
    return SHORTER


def test_edit_returns_proposal_with_diff_and_apply_records_edit(root):
    c, deps = client(root, edit_reply)
    r = c.post("/edit", json={"path": "filed/Letters/note.md", "instruction": "shorten it"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kind"] == "proposal"
    item = body["proposal"]["items"][0]
    assert item["op"] == "edit" and item["new_text"] == SHORTER
    ops = [(d["op"], d["text"]) for d in item["diff"]]
    assert ("del", "I am writing about the rent.") in ops and ("add", "About the rent.") in ops
    assert (root / "filed/Letters/note.md").read_text(encoding="utf-8") == LETTER  # not yet
    done = c.post("/apply", json={"token": body["proposal"]["token"], "item_ids": "all"}).json()
    assert done["applied"] == ["i1"], done
    assert (root / "filed/Letters/note.md").read_text(encoding="utf-8") == SHORTER
    ev = history.events(root)[-1]
    ch = ev["changes"][0]
    assert ev["kind"] == "edit" and ev["actor"] == "ai"
    assert ch["before"] == ch["after"] == "filed/Letters/note.md"
    assert (root / "state/blobs" / ch["sha_before"]).read_text(encoding="utf-8") == LETTER
    assert (root / "state/blobs" / ch["sha_after"]).read_text(encoding="utf-8") == SHORTER
    rec = next(iter(load_manifest(root).values()))
    assert "About the rent." in rec["text"] and "Note to landlord" in rec["text"]
    assert deps.memory.upserts[-1]["text"] == rec["text"]
    # reverting the edit refreshes the search record too
    out = c.post("/revert", json={"event_id": ev["id"]}).json()
    assert out["kind"] == "revert"
    assert (root / "filed/Letters/note.md").read_text(encoding="utf-8") == LETTER
    rec = next(iter(load_manifest(root).values()))
    assert "I am writing about the rent." in rec["text"]
    assert "I am writing about the rent." in deps.memory.upserts[-1]["text"]


def test_edit_apply_skips_when_file_changed(root):
    c, _ = client(root, edit_reply)
    p = c.post("/edit", json={"path": "filed/Letters/note.md", "instruction": "shorten"}).json()
    (root / "filed/Letters/note.md").write_text("changed meanwhile\n", encoding="utf-8")
    done = c.post("/apply", json={"token": p["proposal"]["token"], "item_ids": "all"}).json()
    assert done["applied"] == [] and done["skipped"]
    assert (root / "filed/Letters/note.md").read_text(encoding="utf-8") == "changed meanwhile\n"


def test_edit_refuses_binary(root):
    c, _ = client(root, edit_reply)
    r = c.post("/edit", json={"path": "filed/Contracts/lease.pdf", "instruction": "shorten"})
    assert r.status_code == 415
    assert c.post("/edit", json={"path": "filed/nope.md", "instruction": "x"}).status_code == 404
    assert c.post("/edit", json={"path": "../x.md", "instruction": "x"}).status_code == 404
    assert history.events(root) == []


def test_chat_edit_picks_one_document(root):
    def reply(prompt, read_dir=None):
        if "Which of these documents" in prompt:
            return json.dumps({"paths": ["filed/Letters/note.md"]})
        return SHORTER
    c, _ = client(root, reply)
    r = c.post("/chat", json={"message": "shorten my note to the landlord"}).json()
    assert r["kind"] == "proposal" and r["proposal"]["items"][0]["op"] == "edit"
    c2, _ = client(root, lambda p, read_dir=None: json.dumps({"paths": []}))
    r = c2.post("/chat", json={"message": "shorten my note to the landlord"}).json()
    assert r["kind"] == "answer" and "Which document" in r["reply"]


def test_restore_version_writes_blob_and_records_event(root):
    c, deps = client(root, edit_reply)
    p = c.post("/edit", json={"path": "filed/Letters/note.md", "instruction": "shorten"}).json()
    c.post("/apply", json={"token": p["proposal"]["token"], "item_ids": "all"})
    first = history.events(root)[-1]["changes"][0]["sha_before"]
    r = c.post("/restore-version", json={"path": "filed/Letters/note.md", "sha": first})
    assert r.status_code == 200, r.text
    assert (root / "filed/Letters/note.md").read_text(encoding="utf-8") == LETTER
    ev = history.events(root)[-1]
    assert ev["kind"] == "edit" and ev["actor"] == "you"
    assert ev["meta"]["restored_from"] == first
    assert ev["changes"][0]["sha_after"] == first
    assert "I am writing" in next(iter(load_manifest(root).values()))["text"]
    # unknown blob / not-a-version / missing file change nothing
    other = history.store_blob(root, root / "filed/Letters/other.md")
    for body in ({"path": "filed/Letters/note.md", "sha": other},
                 {"path": "filed/Letters/note.md", "sha": "zz"},
                 {"path": "filed/missing.md", "sha": first}):
        n = len(history.events(root))
        assert c.post("/restore-version", json=body).json()["kind"] == "restore"
        assert len(history.events(root)) == n


def test_compare_text_diff(root):
    c, _ = client(root, lambda p, read_dir=None: "")
    r = c.post("/compare", json={"a": "filed/Letters/note.md", "b": "filed/Letters/other.md"})
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "text"
    assert {"op": "del", "text": "Thanks,"} in body["lines"]
    assert {"op": "add", "text": "Hello"} in body["lines"]
    sha = history.store_blob(root, root / "filed/Letters/note.md")
    same = c.post("/compare", json={"a": "sha:" + sha, "b": "filed/Letters/note.md"}).json()
    assert same["mode"] == "text" and all(x["op"] == "same" for x in same["lines"])
    assert history.events(root) == []
    assert workspace._diff_slot.acquire(blocking=False)
    try:
        r = c.post("/compare", json={"a": "filed/Letters/note.md", "b": "filed/Letters/other.md"})
        assert r.status_code == 429
    finally:
        workspace._diff_slot.release()


def test_compare_binary_uses_private_dir_and_parses_json(root):
    seen = {}

    def reply(prompt, read_dir=None):
        d = Path(read_dir)
        seen["dir"] = d
        seen["files"] = sorted(p.name for p in d.iterdir())
        seen["bytes"] = sorted(p.read_bytes() for p in d.iterdir())
        return ('Sure: {"summary": "Rent went up.", "changes": [{"field": "Monthly rent", '
                '"before": "$1,450", "after": "$1,520"}]}')
    c, _ = client(root, reply)
    r = c.post("/compare", json={"a": "filed/Contracts/lease.pdf",
                                 "b": "filed/Contracts/renewal.pdf"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "ai" and body["summary"] == "Rent went up."
    assert body["changes"] == [{"field": "Monthly rent", "before": "$1,450", "after": "$1,520"}]
    assert seen["files"] == ["document-a.pdf", "document-b.pdf"]
    assert seen["bytes"] == [b"%PDF-1.4 lease 1450", b"%PDF-1.4 lease 1520"]
    assert str(root) not in str(seen["dir"])
    assert not seen["dir"].exists()  # removed afterwards
    assert history.events(root) == []


def test_compare_binary_failure_cleans_up(root):
    seen = {}

    def reply(prompt, read_dir=None):
        seen["dir"] = Path(read_dir)
        return "no json here"
    c, _ = client(root, reply)
    r = c.post("/compare", json={"a": "filed/Contracts/lease.pdf", "b": "filed/Letters/note.md"})
    assert r.status_code == 502 and not seen["dir"].exists()


def test_compare_needs_two(root):
    def reply(prompt, read_dir=None):
        return json.dumps({"paths": ["filed/Letters/note.md"]})
    c, _ = client(root, reply)
    r = c.post("/chat", json={"message": "compare the lease with it"}).json()
    assert r["reply"] == "Which two documents should I compare?"
    c2, _ = client(root, lambda p, read_dir=None: json.dumps(
        {"paths": ["filed/Letters/note.md", "filed/Letters/other.md"]}))
    r = c2.post("/chat", json={"message": "compare my note and the other one"}).json()
    assert r["kind"] == "compare" and r["mode"] == "text"
    assert c.post("/compare", json={"a": "filed/Letters/note.md", "b": "filed/gone.md"}
                  ).status_code == 404


def test_intents():
    assert classify("Rewrite my draft letter to be shorter") == "edit"
    assert classify("shorten the note") == "edit"
    assert classify("Draft a letter to my landlord") == "draft"
    assert classify("make calendar reminders") == "calendar"
    assert classify("make a calendar of the deadlines in my documents") == "calendar"
    assert classify("compare the lease and the renewal") == "compare"
    assert classify("what's the difference between these") == "compare"
    assert classify("what is the difference between a and b") == "compare"
    assert classify("diff a b") == "compare"
    for q in ("Summarise this document", "Summarise all", "summarize my documents",
              "summarize the letter from my landlord"):
        assert classify(q) == "summarise", q
    for q in ("make sure my document is filed", "fix the date on my document"):
        assert classify(q) == "question", q
    for q in ("Rewrite the draft to be more formal", "make the letter more polite",
              "Shorten my note", "rewrite my note with a summary"):
        assert classify(q) == "edit", q
    assert classify("Draft a reminder letter") == "draft"
