from datetime import date

import pytest

from fakes import FakeSprite, make_deps
from rewind import work
from rewind.state import load_manifest, read_pos, save_manifest

TODAY = date(2026, 11, 25)


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed/Receipts", "filed/Bills", "journal", "state"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "filed/Receipts/a.pdf").write_text("a")
    (tmp_path / "filed/Receipts/b.pdf").write_text("b")
    (tmp_path / "filed/Bills/x.pdf").write_text("x")
    (tmp_path / "state/secret.json").write_text("{}")
    (tmp_path / "filed/deadlines.md").write_text("t")
    save_manifest(tmp_path, {
        "doc-a": {"_id": "doc-a", "title": "Cafe receipt", "path": "filed/Receipts/a.pdf"},
        "doc-b": {"_id": "doc-b", "title": "Shop receipt", "path": "filed/Receipts/b.pdf"},
        "doc-x": {"_id": "doc-x", "title": "Electric bill", "party": "Power Co",
                  "due_date": "2026-12-09", "path": "filed/Bills/x.pdf"},
    })
    return tmp_path


def deps_with(root, reply):
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    deps.run_claude = (lambda p: reply) if isinstance(reply, str) else reply
    return deps, sprite


def test_pick_paths_filters_nonexistent_and_outside_filed(root):
    deps, _ = deps_with(root, '{"paths": ["filed/Receipts/a.pdf","../state/index.json",'
                              '"filed/nope.pdf","filed/deadlines.md","state/secret.json"]}')
    assert work.pick_paths("delete the receipts", root, deps) == ["filed/Receipts/a.pdf"]


def test_pick_paths_drops_traversal_and_dedupes(root):
    deps, _ = deps_with(root, 'Here: {"paths": ["filed/../state/secret.json",'
                              '"filed/Receipts/a.pdf","filed/Receipts/a.pdf", 5]} ok')
    assert work.pick_paths("x", root, deps) == ["filed/Receipts/a.pdf"]


@pytest.mark.parametrize("reply", ["Sure! the receipts", "{not json}", '{"paths": "a"}', "[]"])
def test_pick_paths_junk_returns_empty(root, reply):
    deps, _ = deps_with(root, reply)
    assert work.pick_paths("delete the receipts", root, deps) == []


def test_pick_paths_claude_failure_returns_empty(root):
    def boom(p):
        raise RuntimeError("x")

    deps, _ = deps_with(root, boom)
    assert work.pick_paths("delete the receipts", root, deps) == []


def test_pick_paths_prompt_lists_titles(root):
    seen = []
    deps, _ = deps_with(root, lambda p: seen.append(p) or '{"paths": []}')
    work.pick_paths("delete the receipts", root, deps)
    assert "filed/Receipts/a.pdf" in seen[0] and "Cafe receipt" in seen[0]
    assert "deadlines.md" not in seen[0]


def test_draft_writes_file_and_checkpoint(root):
    letter = "Dear Landlord,\n\nI will not renew. [Your name]"
    deps, sprite = deps_with(root, lambda p: letter)
    reply = work.draft("draft a non-renewal notice for my lease", root, deps, TODAY)
    name = "2026-11-25_draft-a-non-renewal-notice-for-my-lease.md"
    assert (root / "filed/Drafts" / name).read_text(encoding="utf-8") == letter
    assert sprite.comments() == ["rw|draft|0|Drafted: Non-renewal notice for my lease"]
    assert read_pos(root) == 1
    assert reply.startswith(letter)
    assert f"/download?path=filed/Drafts/{name}" in reply


def test_draft_truncates_reply_and_uniquifies(root):
    deps, _ = deps_with(root, lambda p: "x" * 1000)
    r1 = work.draft("letter", root, deps, TODAY)
    r2 = work.draft("letter", root, deps, TODAY)
    assert r1.startswith("x" * 600) and "x" * 601 not in r1
    assert (root / "filed/Drafts/2026-11-25_letter.md").exists()
    assert (root / "filed/Drafts/2026-11-25_letter-2.md").exists()
    assert "letter-2.md" in r2


def test_draft_uses_existing_hits_only(root):
    seen = []
    deps, _ = deps_with(root, lambda p: seen.append(p) or "Dear X")
    deps.memory.search = lambda q, k=5: [
        {"path": "filed/Bills/x.pdf", "text": "ELECTRIC TEXT"},
        {"path": "filed/gone.pdf", "text": "STALE TEXT"}]
    work.draft("remind Power Co", root, deps, TODAY)
    assert "ELECTRIC TEXT" in seen[0] and "STALE TEXT" not in seen[0]


def test_draft_with_no_hits_still_drafts(root):
    deps, sprite = deps_with(root, lambda p: "Dear X")
    deps.memory.search = lambda q, k=5: []
    assert "Dear X" in work.draft("write a thank you", root, deps, TODAY)
    assert len(sprite.checkpoints) == 1


def test_draft_claude_failure_takes_no_checkpoint(root):
    def boom(p):
        raise RuntimeError("x")

    deps, sprite = deps_with(root, boom)
    with pytest.raises(RuntimeError):
        work.draft("letter", root, deps, TODAY)
    assert sprite.comments() == [] and read_pos(root) == 0


def test_trash_paths_updates_everything(root):
    (root / "filed/deadlines.ics").write_text("old")
    deps, sprite = deps_with(root, "")
    reply = work.trash_paths(root, deps, ["filed/Receipts/a.pdf", "filed/Bills/x.pdf"], "you")
    assert "2 documents" in reply
    assert sprite.comments() == ["rw|trash|0|Moved 2 documents to Trash"]
    assert read_pos(root) == 1
    assert not (root / "filed/Receipts/a.pdf").exists() and not (root / "filed/Bills/x.pdf").exists()
    assert (root / "filed/Receipts/b.pdf").exists()
    assert list(load_manifest(root)) == ["doc-b"]
    assert sorted(deps.memory.deleted[0]) == ["doc-a", "doc-x"]
    assert "Power Co" not in (root / "filed/deadlines.md").read_text(encoding="utf-8")
    assert b"Electric" not in (root / "filed/deadlines.ics").read_bytes()


def test_delete_without_ics_does_not_create_one(root):
    deps, _ = deps_with(root, "")
    work.trash_paths(root, deps, ["filed/Receipts/a.pdf"], "you")
    assert not (root / "filed/deadlines.ics").exists()


def test_delete_survives_pinecone_delete_failure(root):
    deps, sprite = deps_with(root, "")

    def boom(ids):
        raise RuntimeError("pinecone down")

    deps.memory.delete = boom
    work.trash_paths(root, deps, ["filed/Receipts/a.pdf"], "you")
    assert not (root / "filed/Receipts/a.pdf").exists()
    assert "doc-a" not in load_manifest(root)
    assert read_pos(root) == 1


def test_trash_paths_refuses_unsafe_paths(root):
    deps, sprite = deps_with(root, "")
    work.trash_paths(root, deps, ["state/secret.json", "filed/deadlines.md", "../x"], "you")
    assert (root / "state/secret.json").exists() and (root / "filed/deadlines.md").exists()


def test_pick_paths_normalizes_and_dedupes_spellings(root):
    import json
    spellings = ["filed/./Receipts/a.pdf", "filed//Receipts/a.pdf", r"filed\Receipts\a.pdf",
                 "filed/Receipts/a.pdf", "filed/DEADLINES.md"]
    deps, _ = deps_with(root, json.dumps({"paths": spellings}))
    assert work.pick_paths("x", root, deps) == ["filed/Receipts/a.pdf"]


@pytest.mark.parametrize("spelling", ["filed/./Receipts/a.pdf", "filed//Receipts/a.pdf",
                                      r"filed\Receipts\a.pdf"])
def test_delete_odd_spelling_updates_manifest(root, spelling):
    deps, _ = deps_with(root, "")
    work.trash_paths(root, deps, [spelling], "you")
    assert not (root / "filed/Receipts/a.pdf").exists()
    assert "doc-a" not in load_manifest(root)
    assert deps.memory.deleted == [["doc-a"]]


def test_delete_duplicate_spellings_delete_once(root):
    deps, sprite = deps_with(root, "")
    reply = work.trash_paths(root, deps, ["filed/Receipts/a.pdf", "filed/./Receipts/a.pdf"], "you")
    assert "1 document" in reply and "2 documents" not in reply
    assert sprite.comments() == ["rw|trash|0|Moved 1 document to Trash"]
    assert read_pos(root) == 1


def test_delete_protected_name_case_insensitive(root):
    deps, sprite = deps_with(root, "")
    work.trash_paths(root, deps, ["filed/Deadlines.MD"], "you")
    assert (root / "filed/deadlines.md").exists() and sprite.comments() == []


def test_pick_paths_canonicalizes_case(root):
    deps, _ = deps_with(root, '{"paths": ["filed/receipts/a.pdf", "FILED/RECEIPTS/A.PDF"]}')
    assert work.pick_paths("x", root, deps) == ["filed/Receipts/a.pdf"]


def test_delete_lowercase_spelling_removes_manifest_record(root):
    deps, _ = deps_with(root, "")
    work.trash_paths(root, deps, ["filed/receipts/a.pdf"], "you")
    assert not (root / "filed/Receipts/a.pdf").exists()
    assert "doc-a" not in load_manifest(root)
    assert deps.memory.deleted == [["doc-a"]]


def test_delete_mixed_case_pair_deletes_once(root):
    deps, sprite = deps_with(root, "")
    reply = work.trash_paths(root, deps, ["filed/Receipts/a.pdf", "filed/receipts/a.pdf"], "you")
    assert "1 document" in reply and "2 documents" not in reply
    assert sprite.comments() == ["rw|trash|0|Moved 1 document to Trash"]
    assert read_pos(root) == 1


def _moves(root, pairs):
    import json
    (root / "journal/moves.json").write_text(json.dumps(pairs), encoding="utf-8")


def test_put_back_uses_original_name_from_journal(root):
    _moves(root, [["inbox/old.pdf", "filed/Receipts/a.pdf"],
                  ["inbox/cafe receipt.pdf", "filed/Receipts/a.pdf"]])  # newest wins
    (root / "inbox/cafe receipt.pdf").write_text("taken")  # name already used -> unique
    deps, sprite = deps_with(root, '{"paths": ["filed/Receipts/a.pdf", "filed/Receipts/b.pdf"]}')
    reply = work.put_back("put the receipts back", root, deps)
    assert "2 documents" in reply
    assert sprite.comments() == ["rw|restore-files|0|Put 2 documents back in the inbox"]
    assert read_pos(root) == 1
    assert (root / "inbox/cafe receipt-2.pdf").read_text() == "a"
    assert (root / "inbox/b.pdf").read_text() == "b"  # no journal entry: basename
    assert not (root / "filed/Receipts/a.pdf").exists()


def test_put_back_updates_manifest_and_deadlines(root):
    (root / "filed/deadlines.ics").write_text("old")
    deps, _ = deps_with(root, '{"paths": ["filed/Bills/x.pdf"]}')
    work.put_back("put the electric bill back", root, deps)
    assert (root / "inbox/x.pdf").exists()
    assert "doc-x" not in load_manifest(root)
    assert deps.memory.deleted == [["doc-x"]]
    assert "Power Co" not in (root / "filed/deadlines.md").read_text(encoding="utf-8")
    assert b"Electric" not in (root / "filed/deadlines.ics").read_bytes()


def test_put_back_survives_pinecone_failure(root):
    deps, _ = deps_with(root, '{"paths": ["filed/Receipts/a.pdf"]}')

    def boom(ids):
        raise RuntimeError("down")

    deps.memory.delete = boom
    work.put_back("put it back", root, deps)
    assert (root / "inbox/a.pdf").exists() and "doc-a" not in load_manifest(root)


def test_put_back_nothing_picked(root):
    deps, sprite = deps_with(root, "junk")
    assert work.put_back("put the ghost back", root, deps) == work.PUT_BACK_NO_PICK
    assert sprite.comments() == [] and read_pos(root) == 0


def test_delete_and_put_back_pick_at_rate_limit_say_so(tmp_path):
    from rewind.app import create_app
    from fastapi.testclient import TestClient
    for d in ("inbox", "filed", "journal"):
        (tmp_path / d).mkdir()
    (tmp_path / "filed" / "lease").mkdir()
    (tmp_path / "filed" / "lease" / "a.pdf").write_text("x")
    deps = make_deps()
    c = TestClient(create_app(tmp_path, deps, sync_on_start=False, clock=lambda: 1000.0))
    from rewind.app import RATE_LIMIT
    for _ in range(RATE_LIMIT):
        deps.run_claude("x")
    for msg in ("delete the lease", "put back the lease file I deleted"):
        r = c.post("/chat", json={"message": msg}).json()
        assert r["reply"] == "I've done a lot of thinking this hour — give me a few minutes.", msg


def test_pick_paths_reraises_claude_limit(root):
    from rewind.limits import ClaudeLimit

    def limit(p):
        raise ClaudeLimit("hit your limit · resets 7pm")

    deps, _ = deps_with(root, limit)
    with pytest.raises(ClaudeLimit):
        work.pick_paths("delete the receipts", root, deps)


@pytest.mark.parametrize("request_text,label", [
    ("draft a lease non-renewal notice", "Drafted: Lease non-renewal notice"),
    ("Write me a thank you note", "Drafted: Thank you note"),
    ("prepare the tax summary", "Drafted: Tax summary"),
    ("create an appeal letter", "Drafted: Appeal letter"),
    ("letter to Power Co", "Drafted: Letter to Power Co"),
])
def test_draft_label_strips_leading_verb(root, request_text, label):
    deps, sprite = deps_with(root, lambda p: "Dear X")
    work.draft(request_text, root, deps, TODAY)
    assert sprite.comments() == [f"rw|draft|0|{label}"]
