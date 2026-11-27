"""Requests that need filed documents answer honestly when there are none."""
from fastapi.testclient import TestClient

from fakes import make_deps
from rewind.app import create_app


def _client(tmp_path):
    for d in ("inbox", "filed", "journal"):
        (tmp_path / d).mkdir()
    return TestClient(create_app(tmp_path, make_deps(), restore_delay=0,
                                 rollback_delay=0, sync_on_start=False))


def test_organise_on_empty_workspace_never_claims_tidy(tmp_path):
    r = _client(tmp_path).post("/chat", json={"message": "Organise my documents"}).json()
    assert "tidy" not in r["reply"]
    assert "Load sample documents" in r["reply"]


def test_tidy_up_on_empty_workspace(tmp_path):
    c = _client(tmp_path)
    for msg in ("Find duplicates", "Organise my documents and rename them to be shorter"):
        r = c.post("/chat", json={"message": msg}).json()
        assert "tidy" not in r["reply"] and "empty" in r["reply"], (msg, r)


def test_organise_with_only_inbox_sorts_it(tmp_path):
    c = _client(tmp_path)
    (tmp_path / "inbox" / "bill.pdf").write_bytes(b"%PDF-1.4 bill")
    r = c.post("/chat", json={"message": "Organise my documents"}).json()
    assert "tidy" not in r["reply"]
    assert r["kind"] == "job_started", r
