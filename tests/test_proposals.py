import hashlib
import json
import time
from datetime import date

import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind import history, proposals, work
from rewind.app import create_app
from rewind.intents import classify
from rewind.state import load_manifest, read_pos, save_manifest


def pid(path):
    return "doc-" + hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]


MANIFEST = {
    pid("filed/Receipts/a.pdf"): {"_id": pid("filed/Receipts/a.pdf"), "title": "Cafe receipt",
                                  "path": "filed/Receipts/a.pdf"},
    pid("filed/Bills/x.pdf"): {"_id": pid("filed/Bills/x.pdf"), "title": "Electric bill",
                               "due_date": "2026-12-09", "party": "Power Co",
                               "path": "filed/Bills/x.pdf"},
}


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed/Receipts", "filed/Bills", "journal", "state"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "filed/Receipts/a.pdf").write_text("a")
    (tmp_path / "filed/Bills/x.pdf").write_text("x")
    save_manifest(tmp_path, json.loads(json.dumps(MANIFEST)))
    return tmp_path


class Memory:
    def __init__(self):
        self.upserts, self.deleted = [], []

    def upsert(self, records):
        self.upserts.append([r["_id"] for r in records])

    def delete(self, ids):
        self.deleted.append(list(ids))

    def delete_all(self):
        pass

    def search(self, q, k=5):
        return []


def client(root, reply=lambda p: "", extract=None):
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite, extract=extract)
    deps.memory = Memory()
    deps.run_claude = reply
    app = create_app(root, deps, restore_delay=0, rollback_delay=0, sync_on_start=False,
                     today=lambda: date(2026, 11, 25))
    return TestClient(app), sprite, deps


def wait_status(c, want, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        s = c.get("/status").json()
        if s["state"] == want:
            return s
        time.sleep(0.02)
    raise AssertionError(f"never reached {want}: {s}")


def organise_reply(items):
    return lambda p: json.dumps({"items": items})


ORGANISE = [
    {"op": "rename", "path": "filed/Receipts/a.pdf", "to": "filed/Receipts/cafe-receipt.pdf",
     "reason": "A clearer name"},
    {"op": "move", "path": "filed/Bills/x.pdf", "to": "filed/Utilities/x.pdf",
     "reason": "It's a utility bill"},
]


def organised(root):
    """Apply the ORGANISE proposal through the app; return (client, sprite, deps, event)."""
    c, sprite, deps = client(root, organise_reply(ORGANISE))
    r = c.post("/chat", json={"message": "tidy up my documents"}).json()
    assert r["kind"] == "proposal"
    done = c.post("/apply", json={"token": r["proposal"]["token"], "item_ids": "all"}).json()
    assert len(done["applied"]) == 2, done
    return c, sprite, deps, history.events(root)[-1]


# ---- proposals ----

def test_sort_returns_proposal_and_apply_moves_with_one_event(root):
    (root / "inbox/a.pdf").write_text("one")
    (root / "inbox/b.pdf").write_text("two")
    c, sprite, deps = client(root)
    assert c.post("/chat", json={"message": "sort my inbox"}).json()["kind"] == "job_started"
    s = wait_status(c, "proposal")
    p = s["proposal"]
    assert p["actor"] == "ai" and p["kind"] == "sort" and p["token"] and p["title"]
    assert [i["op"] for i in p["items"]] == ["move", "move"]
    assert [i["path"] for i in p["items"]] == ["inbox/a.pdf", "inbox/b.pdf"]
    tos = [i["to"] for i in p["items"]]
    assert all(t.startswith("filed/lease/") for t in tos) and len(set(tos)) == 2
    assert all("lease" in i["reason"].lower() for i in p["items"])
    assert ("a.pdf", "reading") in [(e["doc"], e["stage"]) for e in s["events"]]
    # nothing happened yet
    assert (root / "inbox/a.pdf").exists() and sprite.comments() == []
    assert history.events(root) == []

    r = c.post("/apply", json={"token": p["token"], "item_ids": "all"}).json()
    assert r["kind"] == "applied" and r["applied"] == ["i1", "i2"] and r["skipped"] == []
    assert "Sorted 2 documents" in r["reply"]
    assert not (root / "inbox/a.pdf").exists()
    assert all((root / t).exists() for t in tos)
    assert sprite.comments() == ["rw|sort|0|Sorted 2 documents"]
    [ev] = history.events(root)
    assert (ev["actor"], ev["kind"]) == ("ai", "organise")
    assert ev["meta"]["proposal_title"] == p["title"]
    assert [ch["after"] for ch in ev["changes"]] == tos
    assert {r["path"] for r in load_manifest(root).values()} >= set(tos)
    done = wait_status(c, "done")
    assert ("a.pdf", "filed") in [(e["doc"], e["stage"]) for e in done["events"]]
    assert "proposal" not in done
    assert read_pos(root) == 1
    # the token is spent
    again = c.post("/apply", json={"token": p["token"], "item_ids": "all"}).json()
    assert again["kind"] == "error"


def test_apply_subset_and_stale_items_skipped(root):
    for n in ("a", "b", "c", "d"):
        (root / f"inbox/{n}.pdf").write_text(n)
    c, sprite, deps = client(root)
    c.post("/chat", json={"message": "sort"})
    p = wait_status(c, "proposal")["proposal"]
    ids = {i["path"]: i["id"] for i in p["items"]}
    (root / "inbox/b.pdf").write_text("changed since")   # stale: different content
    (root / "inbox/c.pdf").unlink()                      # stale: gone
    r = c.post("/apply", json={"token": p["token"],
                               "item_ids": [ids["inbox/a.pdf"], ids["inbox/b.pdf"],
                                            ids["inbox/c.pdf"]]}).json()
    assert r["applied"] == [ids["inbox/a.pdf"]]
    assert sorted(s["id"] for s in r["skipped"]) == sorted([ids["inbox/b.pdf"], ids["inbox/c.pdf"]])
    assert all(s["reason"] and s["path"] for s in r["skipped"])
    assert "Sorted 1 document" in r["reply"] and "2" in r["reply"]
    assert (root / "inbox/b.pdf").exists() and (root / "inbox/d.pdf").exists()  # not chosen
    assert sprite.comments() == ["rw|sort|0|Sorted 1 document"]
    [ev] = history.events(root)
    assert len(ev["changes"]) == 1


def test_apply_with_only_stale_items_changes_nothing(root):
    (root / "inbox/a.pdf").write_text("a")
    c, sprite, deps = client(root)
    c.post("/chat", json={"message": "sort"})
    p = wait_status(c, "proposal")["proposal"]
    (root / "inbox/a.pdf").unlink()
    r = c.post("/apply", json={"token": p["token"], "item_ids": "all"}).json()
    assert r["applied"] == [] and len(r["skipped"]) == 1
    assert sprite.comments() == [] and history.events(root) == []


def test_expired_sort_proposal_can_be_sorted_again(root, monkeypatch):
    (root / "inbox/a.pdf").write_text("a")
    c, sprite, deps = client(root)
    c.post("/chat", json={"message": "sort"})
    p = wait_status(c, "proposal")["proposal"]
    real = time.time()
    monkeypatch.setattr(proposals.time, "time", lambda: real + proposals.TTL + 1)
    assert c.get("/status").json()["state"] == "idle"
    assert c.post("/apply", json={"token": p["token"], "item_ids": "all"}).json() == {
        "reply": proposals.EXPIRED, "kind": "error"}
    assert c.post("/chat", json={"message": "sort"}).json()["kind"] == "job_started"
    p2 = wait_status(c, "proposal")["proposal"]
    assert p2["token"] != p["token"]
    assert c.post("/apply", json={"token": p2["token"], "item_ids": "all"}).json()["applied"]


def test_organise_proposal_validates_targets(root):
    (root / "filed/Bills/y.pdf").write_text("y")
    items = [
        {"op": "rename", "path": "filed/Receipts/a.pdf", "to": "filed/Receipts/cafe.pdf",
         "reason": "clearer"},                                                     # ok
        {"op": "move", "path": "filed/Bills/x.pdf", "to": "filed/Utilities/x.pdf",
         "reason": "utility"},                                                     # ok
        {"op": "move", "path": "filed/Bills/y.pdf", "to": "filed/../y.pdf"},       # traversal
        {"op": "move", "path": "filed/Bills/y.pdf", "to": "inbox/y.pdf"},          # outside filed
        {"op": "rename", "path": "filed/Bills/y.pdf", "to": "filed/Bills/y.txt"},  # extension
        {"op": "rename", "path": "filed/Bills/y.pdf", "to": "filed/Bills/x.pdf"},  # collision
        {"op": "rename", "path": "filed/Bills/y.pdf", "to": "filed/Utilities/x.pdf"},  # same target
        {"op": "rename", "path": "filed/Bills/y.pdf", "to": "filed/deadlines.md"},
        {"op": "move", "path": "filed/Nope/z.pdf", "to": "filed/Other/z.pdf"},     # not a file
        {"op": "edit", "path": "filed/Bills/y.pdf", "to": "filed/Bills/w.pdf"},    # bad op
        {"op": "move", "path": "filed/Bills/y.pdf", "to": "/etc/y.pdf"},           # absolute
    ]
    deps = make_deps()
    deps.run_claude = organise_reply(items)
    prop, _extra = proposals.plan_organise("tidy up my documents", root, deps)
    got = [(i["op"], i["path"], i["to"]) for i in prop["items"]]
    assert got == [("rename", "filed/Receipts/a.pdf", "filed/Receipts/cafe.pdf"),
                   ("move", "filed/Bills/x.pdf", "filed/Utilities/x.pdf")]
    assert prop["actor"] == "ai" and prop["kind"] == "organise"
    assert all(i["id"] and isinstance(i["reason"], str) for i in prop["items"])
    # junk from Claude proposes nothing
    deps.run_claude = lambda p: "Sure! Here's my plan..."
    assert proposals.plan_organise("tidy", root, deps)[0]["items"] == []


def test_organise_apply_moves_manifest_and_pinecone(root):
    c, sprite, deps, ev = organised(root)
    assert (root / "filed/Receipts/cafe-receipt.pdf").read_text() == "a"
    assert (root / "filed/Utilities/x.pdf").read_text() == "x"
    assert not (root / "filed/Bills").exists()  # emptied folder tidied away
    m = load_manifest(root)
    assert set(m) == {pid("filed/Receipts/cafe-receipt.pdf"), pid("filed/Utilities/x.pdf")}
    assert m[pid("filed/Utilities/x.pdf")]["title"] == "Electric bill"
    assert sorted(deps.memory.deleted[-1]) == sorted(MANIFEST)
    assert sorted(deps.memory.upserts[-1]) == sorted(m)
    assert "Utilities/x.pdf" in (root / "filed/deadlines.md").read_text(encoding="utf-8")
    assert ev["actor"] == "ai" and ev["kind"] == "organise"  # one move, one rename: a tie
    assert ev["meta"]["proposal_title"]
    assert len(sprite.comments()) == 1 and sprite.comments()[0].startswith("rw|organise|0|")


def test_organise_intent_routes_and_inbox_sort_still_wins(root):
    assert classify("rename my documents") == "organise"
    assert classify("Tidy up my files") == "organise"
    assert classify("clean up names") == "organise"
    assert classify("please organize my inbox") == "job"
    (root / "inbox/n.pdf").write_text("n")
    c, _, _ = client(root, organise_reply(ORGANISE))
    # inbox has files and no mention of "my documents": an organise verb means sort
    assert c.post("/chat", json={"message": "organise"}).json()["kind"] == "job_started"
    wait_status(c, "proposal")
    r = c.post("/chat", json={"message": "reorganise my documents"}).json()
    assert r["kind"] == "proposal" and r["proposal"]["kind"] == "organise"
    # renaming never means sorting the inbox, even while it has files
    r = c.post("/chat", json={"message": "rename the receipt"}).json()
    assert r["kind"] == "proposal" and r["proposal"]["kind"] == "organise"


def test_delete_returns_trash_proposal(root):
    c, sprite, deps = client(root, lambda p: '{"paths": ["filed/Receipts/a.pdf"]}')
    r = c.post("/chat", json={"message": "delete the receipts"}).json()
    assert r["kind"] == "proposal"
    p = r["proposal"]
    assert p["kind"] == "trash" and p["actor"] == "ai"
    assert [(i["op"], i["path"]) for i in p["items"]] == [("trash", "filed/Receipts/a.pdf")]
    assert (root / "filed/Receipts/a.pdf").exists() and sprite.comments() == []
    done = c.post("/apply", json={"token": p["token"], "item_ids": "all"}).json()
    assert done["applied"] == ["i1"]
    assert done["reply"].startswith("Moved 1 document to Trash.")
    assert not (root / "filed/Receipts/a.pdf").exists()
    assert sprite.comments() == ["rw|trash|0|Moved 1 document to Trash"]
    [ev] = history.events(root)
    assert (ev["kind"], ev["actor"]) == ("trash", "ai")
    assert ev["meta"]["proposal_title"] == p["title"]
    assert pid("filed/Receipts/a.pdf") not in load_manifest(root)


# ---- revert ----

def test_revert_reverses_moves_and_renames(root):
    c, sprite, deps, ev = organised(root)
    reply = history.revert(root, deps, ev["id"])
    assert "2" in reply
    assert (root / "filed/Receipts/a.pdf").read_text() == "a"
    assert (root / "filed/Bills/x.pdf").read_text() == "x"
    assert not (root / "filed/Utilities/x.pdf").exists()
    m = load_manifest(root)
    assert set(m) == set(MANIFEST)
    assert m[pid("filed/Bills/x.pdf")]["path"] == "filed/Bills/x.pdf"
    assert "Bills/x.pdf" in (root / "filed/deadlines.md").read_text(encoding="utf-8")


def test_revert_skips_files_changed_later(root):
    c, sprite, deps, ev = organised(root)
    (root / "filed/Utilities/x.pdf").write_text("edited by hand")
    reply = history.revert(root, deps, ev["id"])
    assert (root / "filed/Receipts/a.pdf").exists()          # reverted
    assert (root / "filed/Utilities/x.pdf").read_text() == "edited by hand"  # left alone
    assert not (root / "filed/Bills/x.pdf").exists()
    assert "filed/Utilities/x.pdf" in reply
    rev = history.events(root)[-1]
    assert rev["meta"]["skipped"] == ["filed/Utilities/x.pdf"]
    assert len(rev["changes"]) == 1


def test_revert_with_nothing_matching_changes_nothing(root):
    c, sprite, deps, ev = organised(root)
    (root / "filed/Utilities/x.pdf").unlink()
    (root / "filed/Receipts/cafe-receipt.pdf").write_text("other")
    n = len(sprite.comments())
    reply = history.revert(root, deps, ev["id"])
    assert "changed" in reply and len(sprite.comments()) == n
    assert history.events(root)[-1]["id"] == ev["id"]


def test_revert_recorded_as_new_event(root):
    c, sprite, deps, ev = organised(root)
    r = c.post("/revert", json={"event_id": ev["id"]}).json()
    assert r["kind"] == "revert"
    rev = history.events(root)[-1]
    assert (rev["kind"], rev["actor"]) == ("revert", "you")
    assert rev["meta"]["reverts"] == ev["id"]
    assert rev["checkpoint"] and sprite.comments()[-1].startswith("rw|revert|1|")
    assert read_pos(root) == 2
    assert {(ch["before"], ch["after"]) for ch in rev["changes"]} == {
        ("filed/Receipts/cafe-receipt.pdf", "filed/Receipts/a.pdf"),
        ("filed/Utilities/x.pdf", "filed/Bills/x.pdf")}
    # a second revert of the same event does nothing
    n = len(sprite.comments())
    again = c.post("/revert", json={"event_id": ev["id"]}).json()
    assert "already" in again["reply"] and again["kind"] == "error" and len(sprite.comments()) == n
    assert c.post("/revert", json={"event_id": "e999"}).json()["kind"] == "error"
    assert len(sprite.comments()) == n


def test_revert_last_intent_picks_newest_ai_event(root):
    for msg in ("undo what you just did", "reverse what you did", "undo the last change",
                "undo your last operation", "rewind what you changed"):
        assert classify(msg) == "revert_last", msg
    assert classify("undo") == "undo" and classify("rewind") == "undo"

    c, sprite, deps, ev = organised(root)
    work.save_checkpoint(root, deps, "Before lunch")  # a newer event, but actor "you"
    r = c.post("/chat", json={"message": "undo what you just did"}).json()
    assert r["kind"] == "revert"
    assert history.events(root)[-1]["meta"]["reverts"] == ev["id"]
    assert (root / "filed/Bills/x.pdf").exists()
    # nothing AI-made is left to rewind
    r = c.post("/chat", json={"message": "undo the last change"}).json()
    assert r["kind"] == "error" and history.events(root)[-1]["kind"] == "revert"
    assert len([e for e in history.events(root) if e["kind"] == "revert"]) == 1


def test_revert_trash_event_recovers_files(root):
    c, sprite, deps = client(root, lambda p: '{"paths": ["filed/Bills/x.pdf"]}')
    p = c.post("/chat", json={"message": "delete the bill"}).json()["proposal"]
    c.post("/apply", json={"token": p["token"], "item_ids": "all"})
    ev = history.events(root)[-1]
    history.revert(root, deps, ev["id"])
    assert (root / "filed/Bills/x.pdf").read_text() == "x"
    assert work.list_trash(root) == []
    m = load_manifest(root)
    assert any(r["path"] == "filed/Bills/x.pdf" and r["title"] == "Electric bill"
               for r in m.values())
    assert "Power Co" in (root / "filed/deadlines.md").read_text(encoding="utf-8")


def test_revert_sort_puts_files_back_in_inbox(root):
    (root / "inbox/a.pdf").write_text("one")
    c, sprite, deps = client(root)
    c.post("/chat", json={"message": "sort"})
    p = wait_status(c, "proposal")["proposal"]
    c.post("/apply", json={"token": p["token"], "item_ids": "all"})
    to = p["items"][0]["to"]
    ev = history.events(root)[-1]
    history.revert(root, deps, ev["id"])
    assert (root / "inbox/a.pdf").read_text() == "one" and not (root / to).exists()
    assert all(r["path"] != to for r in load_manifest(root).values())


def test_revert_create_moves_file_to_trash(root):
    c, sprite, deps = client(root, lambda p: "Dear Landlord")
    c.post("/chat", json={"message": "draft a letter"})
    ev = history.events(root)[-1]
    made = ev["changes"][0]["after"]
    history.revert(root, deps, ev["id"])
    assert not (root / made).exists()
    [t] = work.list_trash(root)
    assert t["original"] == made and (root / t["trash_path"]).read_text() == "Dear Landlord"


def test_revert_skips_derived_files_and_regenerates_them(root):
    c, sprite, deps = client(root)
    r = c.post("/chat", json={"message": "make calendar reminders"}).json()
    assert r["kind"] == "calendar"
    ev = history.events(root)[-1]
    assert ev["changes"][0]["after"] == "filed/deadlines.ics"
    reply = history.revert(root, deps, ev["id"])
    assert (root / "filed/deadlines.ics").exists()  # derived: never restored or trashed
    assert work.list_trash(root) == []
    assert "Nothing" in reply or "nothing" in reply


# ---- review fixes ----

def _status_handler(c):
    return next(r.endpoint for r in c.app.routes if getattr(r, "path", "") == "/status")


@pytest.mark.parametrize("fail", [False, True])
def test_status_poll_during_sort_apply_keeps_the_result(root, fail):
    (root / "inbox/a.pdf").write_text("a")
    c, sprite, deps = client(root)
    seen = []

    def upsert(records):  # runs mid-apply, after the token is spent
        seen.append(_status_handler(c)())
        if fail:
            raise RuntimeError("pinecone down")

    deps.memory.upsert = upsert
    c.post("/chat", json={"message": "sort"})
    token = wait_status(c, "proposal")["proposal"]["token"]
    r = c.post("/apply", json={"token": token, "item_ids": "all"}).json()
    assert seen and seen[0]["state"] == "running" and "proposal" not in seen[0]
    if fail:
        assert r["kind"] == "error"
        assert "rewound" in wait_status(c, "rolled_back")["reply"]
    else:
        assert r["kind"] == "applied"
        assert wait_status(c, "done")["reply"].startswith("Sorted 1 document")


def test_revert_put_back_restores_the_search_record(root):
    c, sprite, deps = client(root, lambda p: '{"paths": ["filed/Bills/x.pdf"]}')
    assert c.post("/chat", json={"message": "put the bill back in the inbox"}).json()[
        "kind"] == "put_back"
    assert all(r["path"] != "filed/Bills/x.pdf" for r in load_manifest(root).values())
    ev = history.events(root)[-1]
    assert ev["meta"]["records"]["filed/Bills/x.pdf"]["title"] == "Electric bill"
    history.revert(root, deps, ev["id"])
    assert (root / "filed/Bills/x.pdf").read_text() == "x"
    rec = load_manifest(root)[pid("filed/Bills/x.pdf")]
    assert rec["title"] == "Electric bill" and rec["path"] == "filed/Bills/x.pdf"
    assert deps.memory.upserts[-1] == [pid("filed/Bills/x.pdf")]
    assert "Power Co" in (root / "filed/deadlines.md").read_text(encoding="utf-8")


# ---- Global Rewind ----

def ai_run(root, trash=True):
    """An AI organise (rename + move), then an AI trash: two AI events, newest = trash."""
    replies = [json.dumps({"items": ORGANISE}), '{"paths": ["filed/Utilities/x.pdf"]}']
    c, sprite, deps = client(root, lambda p: replies.pop(0))
    r = c.post("/chat", json={"message": "tidy up my documents"}).json()
    c.post("/apply", json={"token": r["proposal"]["token"], "item_ids": "all"})
    if trash:
        r = c.post("/chat", json={"message": "delete the bill"}).json()
        done = c.post("/apply", json={"token": r["proposal"]["token"], "item_ids": "all"}).json()
        assert done["applied"], done
    return c, sprite, deps


def test_revert_group_spans_organise_rename_and_trash(root):
    c, sprite, deps = ai_run(root)
    ids = history.ai_run_since_last_you(root)
    assert len(ids) == 2 and ids == [e["id"] for e in reversed(history.events(root))]
    n = len(sprite.comments())
    reply = history.revert_group(root, deps, ids)
    assert reply == ("All 2 operations reversed. Your documents and folders are back the way "
                     "they were.")
    assert (root / "filed/Receipts/a.pdf").read_text() == "a"
    assert (root / "filed/Bills/x.pdf").read_text() == "x"
    assert not (root / "filed/Utilities/x.pdf").exists()
    assert work.list_trash(root) == []
    # one checkpoint, one event
    assert len(sprite.comments()) == n + 1 and sprite.comments()[-1].startswith("rw|revert|")
    evs = history.events(root)
    assert len([e for e in evs if e["kind"] == "revert"]) == 1
    rev = evs[-1]
    assert (rev["actor"], rev["label"]) == ("you", "Rewound 2 operations")
    assert rev["meta"]["reverts"] == ids and rev["meta"]["skipped"] == []
    # nothing left to rewind
    assert history.ai_run_since_last_you(root) == []
    assert history.revert_group(root, deps, ids) == history.NO_AI
    assert len(sprite.comments()) == n + 1


def test_revert_group_skips_files_changed_later(root):
    c, sprite, deps = ai_run(root, trash=False)
    (root / "filed/Utilities/x.pdf").write_text("edited by hand")
    ids = history.ai_run_since_last_you(root)
    reply = history.revert_group(root, deps, ids)
    assert reply.startswith("All 1 operation reversed.")
    assert reply.endswith("I skipped 1 file that changed since.")
    assert (root / "filed/Utilities/x.pdf").read_text() == "edited by hand"
    assert (root / "filed/Receipts/a.pdf").exists()
    assert history.events(root)[-1]["meta"]["skipped"] == ["filed/Utilities/x.pdf"]


def test_revert_group_everything_changed_does_nothing(root):
    c, sprite, deps = ai_run(root, trash=False)
    (root / "filed/Utilities/x.pdf").unlink()
    (root / "filed/Receipts/cafe-receipt.pdf").unlink()
    n = len(sprite.comments())
    reply = history.revert_group(root, deps, history.ai_run_since_last_you(root))
    assert reply == history.ALL_CHANGED and len(sprite.comments()) == n
    assert history.events(root)[-1]["kind"] != "revert"


def test_ai_run_stops_at_the_first_you_event_and_today_does_not(root):
    c, sprite, deps = ai_run(root)
    first, second = [e["id"] for e in history.events(root)]
    work.save_checkpoint(root, deps, "Mine")  # actor "you"
    assert history.ai_run_since_last_you(root) == []
    assert history.ai_today(root) == [second, first]
    assert history.ai_today(root, "1999-01-01") == []


def test_revert_all_route_and_chat(root):
    c, sprite, deps = ai_run(root)
    r = c.post("/revert-all", json={"scope": "run"}).json()
    assert r["kind"] == "revert" and r["reply"].startswith("All 2 operations reversed.")
    assert (root / "filed/Bills/x.pdf").exists()
    # nothing left: sentinel style error
    r = c.post("/revert-all", json={"scope": "run"}).json()
    assert r == {"reply": history.NO_AI, "kind": "error"}
    assert c.post("/revert-all", json={"scope": "bogus"}).status_code == 422


def test_revert_all_chat_and_today_scope(root):
    c, sprite, deps = ai_run(root)
    work.save_checkpoint(root, deps, "Mine")
    r = c.post("/chat", json={"message": "undo everything"}).json()
    assert r == {"reply": history.NO_AI, "kind": "error"}  # the run ended at my checkpoint
    r = c.post("/revert-all", json={"scope": "today"}).json()
    assert r["kind"] == "revert" and "2 operations" in r["reply"]


def test_revert_all_chat_reverses_the_run(root):
    c, sprite, deps = ai_run(root)
    r = c.post("/chat", json={"message": "I don't like the changes"}).json()
    assert r["kind"] == "revert" and r["reply"].startswith("All 2 operations reversed.")
    assert (root / "filed/Receipts/a.pdf").exists()


def test_single_undo_does_not_end_the_ai_run(root):
    c, sprite, deps = ai_run(root)
    first, second = [e["id"] for e in history.events(root)]
    history.revert(root, deps, second)  # "undo last": a single revert by "you"
    assert history.ai_run_since_last_you(root) == [first]
    reply = c.post("/revert-all", json={"scope": "run"}).json()
    assert reply["kind"] == "revert" and reply["reply"].startswith("All 1 operation reversed.")
    assert (root / "filed/Receipts/a.pdf").exists() and (root / "filed/Bills/x.pdf").exists()
