from datetime import date

import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind import history, work
from rewind.app import create_app
from rewind.extract import DocInfo
from rewind.history import Change
from rewind.jobs import run_job


def test_store_blob_dedupes(tmp_path):
    a = tmp_path / "a.txt"
    a.write_text("hello")
    b = tmp_path / "b.txt"
    b.write_text("hello")
    sha1 = history.store_blob(tmp_path, a)
    sha2 = history.store_blob(tmp_path, b)
    assert sha1 == sha2 and len(sha1) == 64
    blobs = list((tmp_path / "state" / "blobs").iterdir())
    assert [p.name for p in blobs] == [sha1]
    assert blobs[0].read_text() == "hello"


def test_record_and_events_roundtrip(tmp_path):
    assert history.events(tmp_path) == []
    e1 = history.record(tmp_path, actor="you", kind="upload", label="Added 1 document",
                        changes=[Change(None, "inbox/x.pdf", None, "abc")], checkpoint="v3")
    e2 = history.record(tmp_path, actor="ai", kind="organise", label="Sorted", changes=[],
                        checkpoint=None, meta={"n": 1})
    assert (e1["id"], e2["id"]) == ("e1", "e2")
    got = history.events(tmp_path)
    assert got == [e1, e2]
    assert got[0]["changes"] == [{"before": None, "after": "inbox/x.pdf",
                                  "sha_before": None, "sha_after": "abc"}]
    assert got[0]["checkpoint"] == "v3" and got[0]["actor"] == "you" and got[0]["time"]
    assert got[1]["meta"] == {"n": 1}


def test_events_skips_corrupt_lines(tmp_path):
    history.record(tmp_path, actor="you", kind="upload", label="a", changes=[], checkpoint=None)
    f = tmp_path / "state" / "events.jsonl"
    with f.open("a", encoding="utf-8") as fh:
        fh.write("{not json\n\n[1,2]\n")
    history.record(tmp_path, actor="you", kind="upload", label="b", changes=[], checkpoint=None)
    got = history.events(tmp_path)
    assert [e["label"] for e in got] == ["a", "b"]
    assert got[1]["id"] == "e2"


def test_versions_follow_moves(tmp_path):
    rec = lambda kind, ch: history.record(tmp_path, actor="you", kind=kind, label=kind,
                                          changes=[ch], checkpoint=None)
    rec("upload", Change(None, "inbox/x.pdf", None, "s1"))
    rec("organise", Change("inbox/x.pdf", "filed/Bills/x.pdf", "s1", "s1"))
    rec("edit", Change("filed/Bills/x.pdf", "filed/Bills/x.pdf", "s1", "s2"))
    rec("rename", Change("filed/Bills/x.pdf", "filed/Bills/y.pdf", "s2", "s2"))
    rec("upload", Change(None, "inbox/other.pdf", None, "z"))
    vs = history.versions(tmp_path, "filed/Bills/y.pdf")
    assert [v["kind"] for v in vs] == ["rename", "edit", "organise", "upload"]
    assert [v["path"] for v in vs] == ["filed/Bills/y.pdf", "filed/Bills/x.pdf",
                                       "filed/Bills/x.pdf", "inbox/x.pdf"]
    assert [v["sha"] for v in vs] == ["s2", "s2", "s1", "s1"]
    assert set(vs[0]) == {"event_id", "time", "actor", "kind", "label", "path", "sha"}
    assert history.versions(tmp_path, "filed/nope.pdf") == []


def info(n):
    return DocInfo("Bills", f"2026-01-0{n}", f"Acme{n}", f"Invoice {n}", 12.5, "USD", None, "s")


def test_sort_records_one_organise_event_with_moves(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    for n in ("a.txt", "b.txt"):
        (inbox / n).write_text(n)
    sprite = FakeSprite(tmp_path)
    deps = make_deps(sprite=sprite, extract=lambda p: info(1 if p.name == "a.txt" else 2))
    run_job(tmp_path, deps)
    evs = history.events(tmp_path)
    assert len(evs) == 1
    e = evs[0]
    assert (e["actor"], e["kind"]) == ("ai", "organise")
    assert e["checkpoint"] == "v1"
    assert len(e["changes"]) == 2
    for c in e["changes"]:
        assert c["before"].startswith("inbox/") and c["after"].startswith("filed/")
        assert c["sha_before"] == c["sha_after"] and len(c["sha_after"]) == 64
        assert (tmp_path / "state" / "blobs" / c["sha_after"]).is_file()
    from rewind.state import load_manifest
    rec = next(iter(load_manifest(tmp_path).values()))
    assert rec["amount_value"] == 12.5 and rec["currency"] == "USD"


def test_upload_records_upload_event(tmp_path):
    for d in ("inbox", "filed", "journal"):
        (tmp_path / d).mkdir()
    client = TestClient(create_app(tmp_path, make_deps(), restore_delay=0, rollback_delay=0,
                                   sync_on_start=False))
    r = client.post("/upload", files=[("files", ("bill.txt", b"pay me", "text/plain"))])
    assert r.status_code == 200
    evs = history.events(tmp_path)
    assert len(evs) == 1
    e = evs[0]
    assert (e["actor"], e["kind"]) == ("you", "upload")
    c = e["changes"][0]
    assert c["before"] is None and c["after"] == "inbox/bill.txt"
    assert (tmp_path / "state" / "blobs" / c["sha_after"]).read_bytes() == b"pay me"


def test_draft_records_create_event(tmp_path):
    for d in ("inbox", "filed", "journal", "state"):
        (tmp_path / d).mkdir()
    sprite = FakeSprite(tmp_path)
    deps = make_deps(sprite=sprite)
    deps.run_claude = lambda p: "Dear X"
    deps.memory.search = lambda q, k=5: []
    work.draft("write a thank you", tmp_path, deps, date(2026, 11, 25))
    (e,) = history.events(tmp_path)
    assert (e["actor"], e["kind"]) == ("ai", "create")
    c = e["changes"][0]
    assert c["before"] is None and c["after"] == "filed/Drafts/2026-11-25_write-a-thank-you.md"
    assert c["sha_after"] and (tmp_path / "state" / "blobs" / c["sha_after"]).is_file()


def test_record_validates_actor_and_kind(tmp_path):
    with pytest.raises(ValueError):
        history.record(tmp_path, actor="bob", kind="upload", label="x", changes=[], checkpoint=None)
    with pytest.raises(ValueError):
        history.record(tmp_path, actor="you", kind="nope", label="x", changes=[], checkpoint=None)
    assert history.events(tmp_path) == []


def test_record_repairs_torn_line(tmp_path):
    history.record(tmp_path, actor="you", kind="upload", label="a", changes=[], checkpoint=None)
    with (tmp_path / "state" / "events.jsonl").open("ab") as f:
        f.write(b'{"id": "e2", "tor')
    history.record(tmp_path, actor="you", kind="upload", label="b", changes=[], checkpoint=None)
    assert [e["label"] for e in history.events(tmp_path)] == ["a", "b"]


def test_calendar_second_run_records_before_sha(tmp_path):
    import json
    from rewind.calendar import ICS_PATH
    from rewind.state import save_manifest
    for d in ("inbox", "filed", "journal", "state"):
        (tmp_path / d).mkdir()
    save_manifest(tmp_path, {"doc-1": {"_id": "doc-1", "title": "Bill", "party": "Power Co",
                                       "due_date": "2026-12-09", "path": "filed/Bills/x.pdf"}})
    client = TestClient(create_app(tmp_path, make_deps(sprite=FakeSprite(tmp_path)),
                                   restore_delay=0, sync_on_start=False,
                                   today=lambda: date(2026, 11, 25)))
    for _ in range(2):
        assert client.post("/chat", json={"message": "make a calendar"}).json()["kind"] == "calendar"
    first, second = history.events(tmp_path)
    assert first["kind"] == "create" and first["changes"][0]["before"] is None
    assert second["kind"] == "edit"
    c = second["changes"][0]
    assert c["before"] == c["after"] == ICS_PATH and c["sha_before"] == first["changes"][0]["sha_after"]
    vs = history.versions(tmp_path, ICS_PATH)
    assert [v["event_id"] for v in vs] == [second["id"], first["id"]]
    assert vs[1]["sha"] == c["sha_before"]
    assert (tmp_path / "state" / "blobs" / c["sha_before"]).is_file()


def test_put_back_records_move_event(tmp_path):
    from rewind.state import save_manifest
    for d in ("inbox", "filed/Bills", "journal", "state"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "filed/Bills/x.pdf").write_text("x")
    save_manifest(tmp_path, {"doc-x": {"_id": "doc-x", "title": "Bill", "path": "filed/Bills/x.pdf"}})
    deps = make_deps(sprite=FakeSprite(tmp_path))
    deps.run_claude = lambda p: '{"paths": ["filed/Bills/x.pdf"]}'
    work.put_back("put the bill back", tmp_path, deps)
    (e,) = history.events(tmp_path)
    assert (e["actor"], e["kind"], e["checkpoint"]) == ("you", "move", "v1")
    c = e["changes"][0]
    assert c["before"] == "filed/Bills/x.pdf" and c["after"] == "inbox/x.pdf"
    assert c["sha_before"] == c["sha_after"]


def test_clean_appends_leave_no_blank_line(tmp_path):
    for i in range(2):
        history.record(tmp_path, actor="you", kind="upload", label=f"x{i}", checkpoint=None,
                       changes=[])
    lines = (tmp_path / "state" / "events.jsonl").read_text(encoding="utf-8").split("\n")
    assert lines[-1] == "" and all(lines[:-1]) and len(lines) == 3
