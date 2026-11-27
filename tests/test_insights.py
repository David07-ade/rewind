from datetime import date

import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind import history, insights
from rewind.app import create_app
from rewind.state import save_manifest


def rec(i, path, **kw):
    base = {"_id": i, "title": i, "path": path, "party": None, "category": "Receipts",
            "date": None, "due_date": None, "amount": None, "currency": "USD",
            "amount_value": None, "text": "", "summary": ""}
    return {**base, **kw}


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed/Bills", "filed/Receipts", "filed/Notes", "journal", "state"):
        (tmp_path / d).mkdir(parents=True)
    files = {
        "filed/Bills/bill.pdf": b"%PDF bill", "filed/Receipts/pay.pdf": b"%PDF pay",
        "filed/Receipts/g1.png": b"png-one", "filed/Receipts/g2.png": b"png-two",
        "filed/Receipts/same_a.pdf": b"%PDF same", "filed/Receipts/same_b.pdf": b"%PDF same",
        "filed/Notes/lease.md": b"# lease",
    }
    for p, b in files.items():
        (tmp_path / p).write_bytes(b)
    save_manifest(tmp_path, {r["_id"]: r for r in [
        rec("bill", "filed/Bills/bill.pdf", title="Electric bill", party="Northgrid Electric, Ltd.",
            category="Bills", date="2026-11-01", due_date="2026-12-09", amount="$86.40",
            amount_value=86.4, text="Electricity usage 412 kWh"),
        rec("pay", "filed/Receipts/pay.pdf", title="Payment", party="Northgrid Electric",
            date="2026-11-20", amount="$86.40", amount_value=86.4, text="payment received"),
        rec("g1", "filed/Receipts/g1.png", title="Greenleaf receipt", party="Greenleaf Market",
            date="2026-11-03", amount="$17.50", amount_value=17.5, text="oat milk sourdough"),
        rec("g2", "filed/Receipts/g2.png", title="Greenleaf receipt copy", party="greenleaf market inc",
            date="2026-11-04", amount="$17.50", amount_value=17.5, text="oat milk"),
        rec("sa", "filed/Receipts/same_a.pdf", title="Same A", party="Pagebound", date="2026-10-21",
            amount_value=42.99),
        rec("sb", "filed/Receipts/same_b.pdf", title="Same B", party="Other", date="2026-09-01",
            amount_value=1.0),
        rec("lease", "filed/Notes/lease.md", title="Lease", party="Juniper Flats", category="Lease",
            date="2026-03-01", due_date="2026-11-10"),
        rec("ghost", "filed/Notes/gone.md", title="Gone", party="Ghost"),
    ]})
    return tmp_path


def client(root):
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    deps.memory.search = lambda q, k=5: [
        {"path": "filed/Bills/bill.pdf", "text": "Electricity usage 412 kWh this month", "score": 0.9},
        {"path": "filed/Notes/gone.md", "text": "ghost", "score": 0.8},
        {"path": "filed/Notes/unknown.md", "text": "x", "score": 0.7}]
    app = create_app(root, deps, restore_delay=0, sync_on_start=False,
                     today=lambda: date(2026, 11, 25))
    return TestClient(app), sprite


def test_search_filters_and_semantic_merge(root):
    c, _ = client(root)
    hits = c.get("/search", params={"q": "power"}).json()
    assert hits[0]["id"] == "bill" and hits[0]["score"] == 0.9
    assert "412 kWh" in hits[0]["snippet"] and "text" not in hits[0]
    assert all(h["path"] != "filed/Notes/gone.md" for h in hits)  # missing file dropped
    # manifest text match is merged with the semantic hit
    both = {h["id"] for h in c.get("/search", params={"q": "oat milk"}).json()}
    assert {"bill", "g1", "g2"} <= both
    # filters apply to semantic hits too
    assert c.get("/search", params={"q": "power", "category": "Receipts"}).json() == [] or \
        all(h["category"] == "Receipts" for h in c.get("/search", params={"q": "power", "category": "Receipts"}).json())
    # filter-only
    ids = lambda **p: {h["id"] for h in c.get("/search", params=p).json()}  # noqa: E731
    assert ids(category="Bills") == {"bill"}
    assert ids(min=40, max=90) == {"bill", "pay", "sa"}
    assert ids(**{"from": "2026-11-03", "to": "2026-11-04"}) == {"g1", "g2"}
    assert ids() == {"bill", "pay", "g1", "g2", "sa", "sb", "lease"}


def test_overview_upcoming_days_left_and_totals(root):
    history.record(root, actor="you", kind="upload", label="Uploaded", changes=[], checkpoint=None)
    c, _ = client(root)
    o = c.get("/overview").json()
    assert o["counts"]["documents"] == 7
    assert o["counts"]["by_category"] == {"Bills": 1, "Lease": 1, "Receipts": 5}
    assert {"category": "Bills", "currency": "USD", "total": 86.4} in o["totals"]
    assert {"category": "Receipts", "currency": "USD", "total": 165.39} in o["totals"]
    assert [(u["title"], u["days_left"]) for u in o["upcoming"]] == [("Lease", -15), ("Electric bill", 14)]
    assert o["upcoming"][1]["amount"] == "$86.40" and o["upcoming"][1]["path"] == "filed/Bills/bill.pdf"
    assert len(o["recent"]) == 1 and o["recent"][0]["label"] == "Uploaded"
    for n in range(7):
        history.record(root, actor="ai", kind="upload", label=f"e{n}", changes=[], checkpoint=None)
    r = c.get("/overview").json()["recent"]
    assert len(r) == 5 and r[0]["label"] == "e6"


def test_duplicates_exact_and_near(root):
    c, _ = client(root)
    groups = c.get("/duplicates").json()
    by = {g["reason"]: g for g in groups}
    assert [d["id"] for d in by["exact"]["docs"]] == ["sb", "sa"]  # oldest first
    assert [d["id"] for d in by["near"]["docs"]] == ["g1", "g2"]
    assert len(groups) == 2


def test_duplicates_chat_returns_trash_proposal(root):
    c, sprite = client(root)
    r = c.post("/chat", json={"message": "find duplicates"}).json()
    assert r["kind"] == "proposal"
    p = r["proposal"]
    assert p["kind"] == "trash"
    assert sorted(i["path"] for i in p["items"]) == ["filed/Receipts/g2.png", "filed/Receipts/same_a.pdf"]
    assert (root / "filed/Receipts/g2.png").exists() and sprite.comments() == []
    done = c.post("/apply", json={"token": p["token"], "item_ids": "all"}).json()
    assert done["kind"] == "applied"
    assert not (root / "filed/Receipts/g2.png").exists()
    assert (root / "filed/Receipts/g1.png").exists()
    r = c.post("/chat", json={"message": "find duplicates"}).json()
    assert r["kind"] == "answer" and "any duplicates" in r["reply"]


def test_related_by_party_and_amount(root):
    c, _ = client(root)
    rel = c.get("/documents/bill").json()["related"]
    assert [d["id"] for d in rel] == ["pay"]  # suffix-insensitive party; same amount
    assert c.get("/documents/lease").json()["related"] == []
    assert {d["id"] for d in c.get("/documents/g1").json()["related"]} == {"g2"}
    assert insights.norm_party("Acme Homes, Ltd.") == "acme homes"
    assert insights.norm_party("The Foo Co.") == "foo"
    assert insights.related(root, "nope") == []
