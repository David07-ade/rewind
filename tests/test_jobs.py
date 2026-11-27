import json
import threading
from pathlib import Path

import pytest

from fakes import FakeSprite
from rewind.actions import undo
from rewind.extract import DocInfo
from rewind.jobs import READ_FAILED, Deps, EmptyInbox, JobFailed, answer, plan_sort, run_job
from rewind.state import load_manifest, read_pos, save_manifest


def info(n, due=None):
    return DocInfo("Bills", f"2026-01-0{n}", f"Acme{n}", f"Invoice {n}", 10.0 * n, "USD", due, f"Summary {n}")


class FakeMemory:
    def __init__(self, calls, hits=None):
        self.calls, self.hits = calls, hits or []
        self.upserts = []

    def upsert(self, records):
        self.calls.append("upsert")
        self.upserts.append(list(records))

    def search(self, query, k=5):
        self.calls.append("search")
        return self.hits

    def delete(self, ids):
        self.calls.append(("delete", list(ids)))


def make(tmp_path, names=("a.txt", "b.txt", "c.txt"), bad=(), hits=None, reply="ok"):
    calls = []
    inbox = tmp_path / "inbox"
    inbox.mkdir(exist_ok=True)
    for n in names:
        (inbox / n).write_text(n)
    prompts = []

    def extract(p):
        calls.append(("extract", p.name))
        if p.name in bad:
            return None
        return info(sorted(names).index(p.name) + 1, due="2026-02-01")

    sprite = FakeSprite(tmp_path)

    def checkpoint(comment):
        calls.append(("checkpoint", comment))
        return sprite.checkpoint(comment)

    def restore(v):
        calls.append(("restore", v))
        sprite.restore(v)

    def rc(prompt):
        prompts.append(prompt)
        return reply

    mem = FakeMemory(calls, hits)
    deps = Deps(extract=extract, memory=mem, checkpoint=checkpoint, restore=restore, run_claude=rc,
                list_checkpoints=sprite.list_checkpoints)
    return deps, calls, mem, prompts


def test_job_reads_first_then_checkpoints_before_moving(tmp_path):
    deps, calls, _, _ = make(tmp_path)
    run_job(tmp_path, deps)
    kinds = [c[0] for c in calls if isinstance(c, tuple)]
    assert kinds[:4] == ["extract"] * 3 + ["checkpoint"]
    assert ("checkpoint", "rw|sort|0|Sorted 3 documents") in calls
    assert kinds.count("checkpoint") == 1


def test_plan_sort_moves_nothing_and_takes_no_checkpoint(tmp_path):
    deps, calls, mem, _ = make(tmp_path)
    plan = plan_sort(tmp_path, deps)
    assert [i["path"] for i in plan.items] == ["inbox/a.txt", "inbox/b.txt", "inbox/c.txt"]
    assert all(i["op"] == "move" and i["to"].startswith("filed/Bills/") for i in plan.items)
    assert all(i["reason"].startswith("Bills") for i in plan.items)
    assert set(plan.infos) == set(plan.shas) == {i["path"] for i in plan.items}
    assert sorted(p.name for p in (tmp_path / "inbox").iterdir()) == ["a.txt", "b.txt", "c.txt"]
    assert not any(c[0] == "checkpoint" for c in calls if isinstance(c, tuple))
    assert mem.upserts == []


def test_job_moves_and_upserts(tmp_path):
    deps, _, mem, _ = make(tmp_path)
    res = run_job(tmp_path, deps)
    assert res.version == "v1"
    assert read_pos(tmp_path) == 1  # committed
    assert len(res.moves) == 3
    assert len(mem.upserts) == 1 and len(mem.upserts[0]) == 3
    assert list((tmp_path / "inbox").iterdir()) == []
    for src, dst in res.moves:
        assert src.startswith("inbox/") and (tmp_path / dst).exists()
    assert res.deadlines.exists()
    assert not (tmp_path / "journal" / "last.json").exists()  # v1 journal is gone
    assert json.loads((tmp_path / "journal" / "moves.json").read_text()) == [list(m) for m in res.moves]
    rec = mem.upserts[0][0]
    assert rec["_id"].startswith("doc-") and len(rec["_id"]) == 20
    assert rec["category"] == "Bills" and rec["due_date"] == "2026-02-01"
    assert "Invoice 1" in rec["text"] and rec["path"].startswith("filed/")


def test_job_bad_doc_needs_review_continues(tmp_path):
    deps, _, mem, _ = make(tmp_path, bad=("b.txt",))
    res = run_job(tmp_path, deps)
    assert len(res.moves) == 3
    assert len(res.needs_review) == 1 and "needs-review" in res.needs_review[0]
    assert (tmp_path / res.needs_review[0]).exists()
    assert len(mem.upserts[0]) == 2


def test_undo_after_job_marks_then_restores_sort_checkpoint(tmp_path):
    deps, calls, _, _ = make(tmp_path)
    run_job(tmp_path, deps)
    calls.clear()
    msg = undo(tmp_path, deps)
    # no memory calls: the restored Sprite rebuilds Pinecone from the manifest at boot
    assert calls == [("checkpoint", "rw|mark|1|Before restoring to “Sorted 3 documents”"), ("restore", "v1")]
    assert msg == "Going back to before “Sorted 3 documents”."
    assert read_pos(tmp_path) == 0


def test_undo_nothing(tmp_path):
    deps, calls, _, _ = make(tmp_path)
    assert undo(tmp_path, deps) == "Nothing to undo yet."
    assert not any(c[0] == "restore" for c in calls if isinstance(c, tuple))


def test_moves_journal_is_cumulative(tmp_path):
    deps, _, _, _ = make(tmp_path, names=("a.txt", "b.txt"))
    (tmp_path / "inbox" / "b.txt").unlink()
    first = run_job(tmp_path, deps).moves
    (tmp_path / "inbox" / "b.txt").write_text("b")
    second = run_job(tmp_path, deps).moves
    moves = json.loads((tmp_path / "journal" / "moves.json").read_text())
    assert moves == [list(m) for m in first + second]
    assert read_pos(tmp_path) == 2


def test_empty_inbox(tmp_path):
    deps, calls, _, _ = make(tmp_path, names=())
    (tmp_path / "inbox" / ".hidden").write_text("x")
    with pytest.raises(EmptyInbox) as e:
        run_job(tmp_path, deps)
    assert str(e.value) == "Your inbox is empty — upload some documents first."
    assert calls == []


def test_answer_with_hits(tmp_path):
    hits = [{"_id": "1", "path": "filed/Bills/x.txt", "text": "Acme bill", "score": 1},
            {"_id": "2", "path": "filed/Bills/x.txt", "text": "more", "score": 1},
            {"_id": "3", "path": "filed/Other/y.txt", "text": "other", "score": 1}]
    deps, _, _, prompts = make(tmp_path, names=(), hits=hits, reply="It is 10 USD.\nUSED: [filed/Bills/x.txt], [filed/Other/y.txt]")
    for rel in ("filed/Bills/x.txt", "filed/Other/y.txt"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    out = answer("How much?", deps, tmp_path)
    assert out == "It is 10 USD.\n\nSources: filed/Bills/x.txt, filed/Other/y.txt"
    assert "How much?" in prompts[0] and "Acme bill" in prompts[0]


def _two_hits(tmp_path, reply):
    hits = [{"_id": "1", "path": "filed/Bills/x.txt", "text": "a", "score": 1},
            {"_id": "2", "path": "filed/Other/y.txt", "text": "b", "score": 1}]
    deps, _, _, prompts = make(tmp_path, names=(), hits=hits, reply=reply)
    for rel in ("filed/Bills/x.txt", "filed/Other/y.txt"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    return answer("?", deps, tmp_path), prompts


def test_answer_lists_only_used_sources(tmp_path):
    out, prompts = _two_hits(tmp_path, "It is 10.\nUSED: [filed/Other/y.txt]")
    assert out == "It is 10.\n\nSources: filed/Other/y.txt"
    assert "USED:" in prompts[0]


def test_answer_without_used_line_falls_back_to_first_hit(tmp_path):
    out, _ = _two_hits(tmp_path, "It is 10.")
    assert out == "It is 10.\n\nSources: filed/Bills/x.txt"


def test_answer_used_matching_nothing_falls_back_and_hides_line(tmp_path):
    out, _ = _two_hits(tmp_path, "It is 10.\nUSED: [filed/nope.txt]")
    assert out == "It is 10.\n\nSources: filed/Bills/x.txt"


def test_answer_never_shows_used_line(tmp_path):
    out, _ = _two_hits(tmp_path, "It is 10.\nused: [filed/Bills/x.txt]\n")
    assert "USED" not in out.upper()


def test_answer_no_hits(tmp_path):
    deps, _, _, prompts = make(tmp_path, hits=[])
    save_manifest(tmp_path, {"filed/x.txt": {"path": "filed/x.txt"}})
    assert answer("?", deps, tmp_path) == "I couldn't find anything about that in your documents."
    assert prompts == []


MSG = "Something went wrong while sorting, so I rewound to snapshot v1 — nothing changed."


def test_reading_failure_changes_nothing_and_needs_no_rollback(tmp_path):
    deps, calls, mem, _ = make(tmp_path)
    inner = deps.extract

    def flaky(p):
        if p.name == "b.txt":
            raise RuntimeError("boom")
        return inner(p)

    deps.extract = flaky
    with pytest.raises(JobFailed) as e:
        run_job(tmp_path, deps)
    assert str(e.value) == READ_FAILED
    assert isinstance(e.value.__cause__, RuntimeError)
    assert not any(c[0] in ("checkpoint", "restore") for c in calls if isinstance(c, tuple))
    assert mem.upserts == []
    assert not (tmp_path / "journal" / "moves.json").exists()
    assert read_pos(tmp_path) == 0  # never committed


@pytest.mark.parametrize("which", ["upsert", "deadlines"])
def test_failed_job_does_not_call_memory_delete(tmp_path, monkeypatch, which):
    deps, calls, mem, _ = make(tmp_path)
    if which == "upsert":
        def bad(records):
            calls.append("upsert")
            raise RuntimeError("boom")
        mem.upsert = bad
    else:
        def bad(root, rows):
            raise RuntimeError("boom")
        monkeypatch.setattr("rewind.jobs.write_deadlines", bad)
    with pytest.raises(JobFailed) as e:
        run_job(tmp_path, deps)
    assert str(e.value) == MSG
    assert not [c for c in calls if isinstance(c, tuple) and c[0] == "delete"]
    assert ("restore", "v1") in calls
    assert not (tmp_path / "journal" / "moves.json").exists()
    assert read_pos(tmp_path) == 0  # never committed


def test_answer_drops_hits_for_missing_files(tmp_path):
    hits = [{"_id": "1", "path": "filed/Bills/gone.txt", "text": "stale", "score": 1},
            {"_id": "2", "path": "filed/Bills/here.txt", "text": "fresh", "score": 1}]
    deps, _, _, prompts = make(tmp_path, names=(), hits=hits, reply="Fresh.")
    (tmp_path / "filed" / "Bills").mkdir(parents=True)
    (tmp_path / "filed" / "Bills" / "here.txt").write_text("x")
    out = answer("?", deps, tmp_path)
    assert out == "Fresh.\n\nSources: filed/Bills/here.txt"
    assert "stale" not in prompts[0]


def test_answer_all_hits_stale_means_no_hits(tmp_path):
    hits = [{"_id": "1", "path": "filed/Bills/gone.txt", "text": "stale", "score": 1}]
    deps, _, _, prompts = make(tmp_path, names=(), hits=hits)
    assert answer("?", deps, tmp_path) == "I couldn't find anything about that in your documents."
    assert prompts == []


def test_undo_does_not_need_memory(tmp_path):
    deps, calls, mem, _ = make(tmp_path)
    run_job(tmp_path, deps)

    def bad(*a, **k):
        raise RuntimeError("gateway down")

    mem.delete = mem.upsert = mem.search = bad
    assert undo(tmp_path, deps) == "Going back to before “Sorted 3 documents”."
    assert ("restore", "v1") in calls


def test_extraction_runs_in_parallel_and_keeps_order(tmp_path):
    deps, calls, _, _ = make(tmp_path)
    inner = deps.extract
    barrier = threading.Barrier(3, timeout=5)  # only passes if all 3 run at once

    def parallel(p):
        barrier.wait()
        return inner(p)

    deps.extract = parallel
    res = run_job(tmp_path, deps)
    assert [src for src, _ in res.moves] == ["inbox/a.txt", "inbox/b.txt", "inbox/c.txt"]
    assert "acme1" in res.moves[0][1] and "acme3" in res.moves[2][1]


def test_extraction_failure_moves_nothing(tmp_path):
    deps, calls, mem, _ = make(tmp_path)

    def boom(p):
        if p.name == "c.txt":
            raise RuntimeError("boom")
        return info(1)

    deps.extract = boom
    with pytest.raises(JobFailed):
        run_job(tmp_path, deps)
    assert sorted(p.name for p in (tmp_path / "inbox").iterdir()) == ["a.txt", "b.txt", "c.txt"]
    assert not any(c[0] in ("checkpoint", "restore") for c in calls if isinstance(c, tuple))


def test_record_amount_formatted(tmp_path):
    deps, _, mem, _ = make(tmp_path, names=("a.txt",))
    run_job(tmp_path, deps)
    assert "10.00 USD" in mem.upserts[0][0]["text"]


def test_run_job_adds_records_to_manifest(tmp_path):
    save_manifest(tmp_path, {"old": {"_id": "old", "path": "filed/old.pdf"}})
    deps, _, mem, _ = make(tmp_path)
    run_job(tmp_path, deps)
    manifest = load_manifest(tmp_path)
    assert "old" in manifest
    assert len(manifest) == 4
    new = [r for k, r in manifest.items() if k != "old"]
    assert all(r["path"].startswith("filed/") for r in new)
    assert {r["_id"] for r in new} == {r["_id"] for r in mem.upserts[0]}


def test_record_has_title_party_amount_date(tmp_path):
    deps, _, mem, _ = make(tmp_path, names=("a.txt",))
    run_job(tmp_path, deps)
    rec = mem.upserts[0][0]
    assert rec["title"] == "Invoice 1" and rec["party"] == "Acme1"
    assert rec["amount"] == "10.00 USD" and rec["date"] == "2026-01-01"


def test_second_batch_keeps_first_batch_deadlines(tmp_path):
    deps, calls, mem, _ = make(tmp_path)
    run_job(tmp_path, deps)
    (tmp_path / "inbox" / "d.txt").write_text("d")
    deps.extract = lambda p: info(4, due="2026-03-01")
    run_job(tmp_path, deps)
    text = (tmp_path / "filed" / "deadlines.md").read_text(encoding="utf-8")
    rows = [ln for ln in text.splitlines()[2:] if ln.strip()]
    assert len(rows) == 4
    assert "Invoice 1 (Acme1)" in text and "Invoice 4 (Acme4)" in text
    assert rows[-1].startswith("| 2026-03-01 |")


def test_sort_label_pluralises(tmp_path):
    deps, calls, mem, _ = make(tmp_path, names=("a.txt",))
    run_job(tmp_path, deps)
    assert ("checkpoint", "rw|sort|0|Sorted 1 document") in calls


def test_job_emits_reading_and_filed_events(tmp_path):
    deps, _, _, _ = make(tmp_path, names=("a.txt", "b.txt"), bad=("b.txt",))
    events = []
    run_job(tmp_path, deps, events.append)
    assert sorted(e["doc"] for e in events if e["stage"] == "reading") == ["a.txt", "b.txt"]
    filed = [e for e in events if e["stage"] == "filed"]
    assert [e["doc"] for e in filed] == ["a.txt"] and filed[0]["to"].startswith("filed/")
    review = [e for e in events if e["stage"] == "review"]
    assert [e["doc"] for e in review] == ["b.txt"] and review[0]["to"].startswith("filed/")
    # every "reading" precedes every move
    first_move = min(i for i, e in enumerate(events) if e["stage"] != "reading")
    assert all(e["stage"] == "reading" for e in events[:first_move])


def test_sort_rewrites_an_existing_calendar(tmp_path):
    deps, _, _, _ = make(tmp_path)
    (tmp_path / "filed").mkdir(exist_ok=True)
    (tmp_path / "filed" / "deadlines.ics").write_text("old")
    run_job(tmp_path, deps)
    ics = (tmp_path / "filed" / "deadlines.ics").read_text(encoding="utf-8")
    assert ics.startswith("BEGIN:VCALENDAR") and "Invoice 1" in ics


def test_sort_does_not_create_a_calendar(tmp_path):
    deps, _, _, _ = make(tmp_path)
    run_job(tmp_path, deps)
    assert not (tmp_path / "filed" / "deadlines.ics").exists()


def test_rate_limited_extract_fails_with_rate_message(tmp_path):
    from rewind.limits import RATE_MSG, RateLimited
    deps, calls, _, _ = make(tmp_path)

    def limited(p):
        raise RateLimited(RATE_MSG)

    deps.extract = limited
    with pytest.raises(JobFailed) as e:
        run_job(tmp_path, deps)
    assert str(e.value) == RATE_MSG
    assert not any(c[0] == "restore" for c in calls if isinstance(c, tuple))
