from fastapi.testclient import TestClient

from fakes import make_deps
from rewind.app import create_app
from rewind.jobs import answer
from rewind.limits import ClaudeLimit
from rewind.state import save_manifest
from rewind.work import summarise


def seeded(tmp_path, inbox=0):
    for d in ("inbox", "filed", "journal"):
        (tmp_path / d).mkdir(exist_ok=True)
    for i in range(inbox):
        (tmp_path / "inbox" / f"f{i}.txt").write_text(f"x{i}")
    return tmp_path


RECS = {
    "filed/bills/water.txt": {"path": "filed/bills/water.txt", "title": "Water bill", "party": "City Water",
                              "category": "bills", "text": "Water bill | City Water", "amount": "$40"},
    "filed/leases/lease.txt": {"path": "filed/leases/lease.txt", "title": "Apartment lease", "party": "Acme Homes",
                               "category": "leases", "text": "Apartment lease | Acme Homes"},
}


def deps_with(fn):
    d = make_deps()
    d.run_claude = fn
    return d


def test_summarise_all(tmp_path):
    root = seeded(tmp_path)
    save_manifest(root, RECS)
    prompts = []
    out = summarise("Summarise all my documents", root, deps_with(lambda p: prompts.append(p) or "Headline"))
    assert "Water bill" in prompts[0] and "Apartment lease" in prompts[0]
    assert out["kind"] == "answer"
    assert "Sources: filed/bills/water.txt, filed/leases/lease.txt" in out["reply"]


def test_summarise_one(tmp_path):
    root = seeded(tmp_path)
    save_manifest(root, RECS)
    (root / "filed/leases").mkdir(parents=True)
    (root / "filed/leases/lease.txt").write_text("Rent is 1000 per month.")
    prompts = []
    out = summarise("Summarise the apartment lease", root, deps_with(lambda p: prompts.append(p) or "- bullet"))
    assert "Rent is 1000" in prompts[0] and "City Water" not in prompts[0]
    assert out["reply"].endswith("Sources: filed/leases/lease.txt")


def test_empty_manifest_inbox_message(tmp_path):
    root = seeded(tmp_path, inbox=3)
    reply = answer("When is rent due?", make_deps(), root)
    assert "still in the inbox" in reply and "Summarise my documents" in reply


def test_empty_everything(tmp_path):
    out = summarise("summarise", seeded(tmp_path), make_deps())
    assert "don't have any documents" in out["reply"]


def test_claude_failure_fallback_and_limit(tmp_path):
    root = seeded(tmp_path)
    save_manifest(root, RECS)

    def boom(p):
        raise RuntimeError("x")

    out = summarise("Summarise all my documents", root, deps_with(boom))
    assert "Water bill" in out["reply"] and out["kind"] == "answer"

    def limit(p):
        raise ClaudeLimit("hit your limit")

    assert summarise("Summarise all my documents", root, deps_with(limit))["kind"] == "error"


def test_chat_routes_summarise(tmp_path):
    root = seeded(tmp_path)
    save_manifest(root, RECS)
    c = TestClient(create_app(root, deps_with(lambda p: "Headline"), sync_on_start=False))
    r = c.post("/chat", json={"message": "Summarise all my documents"}).json()
    assert r["kind"] == "answer" and "Sources:" in r["reply"]


# --- unsorted (inbox) documents -------------------------------------------------------------

import threading
from dataclasses import replace

from rewind import jobs
from rewind.extract import DocInfo
from rewind.jobs import cached_extract, plan_sort
from rewind.limits import RateLimited


def counting_deps(**kw):
    calls = []

    def ex(p):
        calls.append(p.name)
        return DocInfo(title=f"T-{p.stem}", party="Acme", category="bills", date=None, amount=None,
                       currency=None, due_date="2026-12-01", summary="s")

    d = make_deps(extract=ex, **kw)
    return d, calls


def test_cache_hit_miss_store_and_cap(tmp_path, monkeypatch):
    root = seeded(tmp_path, inbox=1)
    d, calls = counting_deps()
    f = root / "inbox" / "f0.txt"
    a = cached_extract(root, d, f)
    b = cached_extract(root, d, f)
    assert a == b and calls == ["f0.txt"]
    assert (root / "state" / "extract_cache.json").is_file()
    assert not (root / "state" / "blobs").exists()
    monkeypatch.setattr(jobs, "CACHE_CAP", 2)
    for i in range(3):
        g = root / "inbox" / f"n{i}.txt"
        g.write_text(f"different {i}")
        cached_extract(root, d, g)
    import json
    assert len(json.loads((root / "state" / "extract_cache.json").read_text())) == 2


def test_plan_sort_reuses_cache(tmp_path):
    root = seeded(tmp_path, inbox=3)
    d, calls = counting_deps()
    events = []
    plan_sort(root, d, events.append)
    assert len(calls) == 3
    plan_sort(root, d, events.append)
    assert len(calls) == 3
    assert {"doc": "f0.txt", "stage": "reading"} in events


def test_summarise_inbox_only(tmp_path):
    root = seeded(tmp_path, inbox=2)
    d, calls = counting_deps()
    prompts = []
    d.run_claude = lambda p: prompts.append(p) or "Headline"
    out = summarise("Summarise all my documents", root, d)
    assert sorted(calls) == ["f0.txt", "f1.txt"]
    assert "T-f0" in prompts[0] and "(unsorted)" in prompts[0]
    assert "Sources:" not in out["reply"] and out["reply"].endswith("it'll be quick, I've already read them).")
    assert sorted(p.name for p in (root / "inbox").iterdir()) == ["f0.txt", "f1.txt"]
    assert load_manifest_empty(root)
    assert d.list_checkpoints() == []
    # a sort straight afterwards re-reads nothing
    plan_sort(root, d)
    assert len(calls) == 2


def load_manifest_empty(root):
    from rewind.state import load_manifest
    return not load_manifest(root)


def test_summarise_named_inbox_doc_and_mixed(tmp_path):
    root = seeded(tmp_path)
    (root / "inbox" / "gas_bill.txt").write_text("g")
    (root / "inbox" / "other.txt").write_text("o")
    save_manifest(root, RECS)
    d, calls = counting_deps()
    prompts = []
    d.run_claude = lambda p: prompts.append(p) or "- b"
    out = summarise("Summarise the gas bill", root, d)
    assert calls == ["gas_bill.txt"] and "T-gas_bill" in prompts[0]
    assert "unsorted" in out["reply"]
    calls.clear()
    out = summarise("Summarise all my documents", root, d)
    assert sorted(calls) == ["other.txt"]  # gas_bill.txt came from the cache
    assert "Water bill" in prompts[-1] and "(unsorted)" in prompts[-1]
    assert "Sources: filed/bills/water.txt" in out["reply"]
    assert "inbox/" not in out["reply"]
    # a filed doc named: inbox untouched
    calls.clear()
    summarise("Summarise the apartment lease", root, d)
    assert calls == []


def test_summarise_inbox_limit(tmp_path):
    root = seeded(tmp_path, inbox=1)

    def boom(p):
        raise ClaudeLimit("hit your limit")

    out = summarise("Summarise all my documents", root, make_deps(extract=boom))
    assert out["kind"] == "error"

    def rl(p):
        raise RateLimited("slow down")

    assert "slow down" in summarise("Summarise all my documents", root, make_deps(extract=rl))["reply"]


def test_summarise_busy_while_sorting_and_flag(tmp_path):
    root = seeded(tmp_path, inbox=2)
    gate, started = threading.Event(), threading.Event()
    d, _ = counting_deps()
    real = d.extract

    def slow(p):
        started.set()
        gate.wait(5)
        return real(p)

    d.extract = slow
    c = TestClient(create_app(root, d, sync_on_start=False))
    assert c.post("/chat", json={"message": "Sort my documents"}).json()["kind"] == "job_started"
    started.wait(5)
    r = c.post("/chat", json={"message": "Summarise all my documents"}).json()
    assert r["kind"] == "busy"
    gate.set()


def test_sort_refused_while_summarising(tmp_path):
    root = seeded(tmp_path, inbox=2)
    gate, started = threading.Event(), threading.Event()
    d, _ = counting_deps()
    real = d.extract

    def slow(p):
        started.set()
        gate.wait(5)
        return real(p)

    d.extract = slow
    c = TestClient(create_app(root, d, sync_on_start=False))
    out = {}
    t = threading.Thread(target=lambda: out.update(c.post(
        "/chat", json={"message": "Summarise all my documents"}).json()))
    t.start()
    started.wait(5)
    assert c.post("/chat", json={"message": "Sort my documents"}).json()["kind"] == "busy"
    gate.set()
    t.join(10)
    assert out["kind"] == "answer"
