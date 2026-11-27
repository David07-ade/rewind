import json

import httpx

import pytest

from rewind import memory as memory_module
from rewind.memory import Memory, MemoryNotConfigured, base_url_from_env

BASE = "https://api.sprites.dev/v1/gateway/pinecone/X/indexes/rewind-docs"


def make(handler):
    return Memory(BASE, httpx.Client(transport=httpx.MockTransport(handler)))


def test_upsert_ndjson_omits_none_due_date():
    seen = {}

    def handler(req):
        seen["req"] = req
        return httpx.Response(200, json={})

    recs = [
        {"_id": "a", "text": "t", "path": "p", "category": "Bills", "due_date": None},
        {"_id": "b", "text": "u", "path": "q", "category": "Tax", "due_date": "2026-01-01"},
    ]
    make(handler).upsert(recs)
    req = seen["req"]
    assert req.method == "POST"
    assert str(req.url) == BASE + "/records/namespaces/default/upsert"
    assert req.headers["content-type"] == "application/x-ndjson"
    assert "authorization" not in req.headers
    lines = req.content.decode().strip().split("\n")
    assert json.loads(lines[0]) == {"_id": "a", "text": "t", "path": "p", "category": "Bills"}
    assert json.loads(lines[1])["due_date"] == "2026-01-01"


def test_search_maps_hits():
    seen = {}

    def handler(req):
        seen["req"] = req
        return httpx.Response(200, json={"result": {"hits": [
            {"_id": "a", "_score": 0.9, "fields": {"text": "hello", "path": "/x"}}]}})

    out = make(handler).search("water bill", k=3)
    assert str(seen["req"].url) == BASE + "/records/namespaces/default/search"
    assert json.loads(seen["req"].content) == {
        "query": {"inputs": {"text": "water bill"}, "top_k": 3},
        "fields": ["text", "path", "category", "title", "amount", "due_date"]}
    assert out == [{"_id": "a", "path": "/x", "text": "hello", "score": 0.9}]


def test_delete_and_empty_skip():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json={})

    m = make(handler)
    m.delete([])
    assert calls == []
    m.delete(["a", "b"])
    assert str(calls[0].url) == BASE + "/vectors/delete"
    assert json.loads(calls[0].content) == {"ids": ["a", "b"], "namespace": "default"}


def test_base_url_from_env(monkeypatch):
    monkeypatch.delenv("REWIND_PINECONE_URL", raising=False)
    assert base_url_from_env() is None
    monkeypatch.setenv("REWIND_PINECONE_URL", "  ")
    assert base_url_from_env() is None
    monkeypatch.setenv("REWIND_PINECONE_URL",
                       "https://api.sprites.dev/v1/gateway/pinecone/<connector-id>/indexes/x")
    assert base_url_from_env() is None  # the README placeholder, copied as is
    monkeypatch.setenv("REWIND_PINECONE_URL", "https://example.test/indexes/x")
    assert base_url_from_env() == "https://example.test/indexes/x"


def test_memory_delete_all_posts_deleteAll():
    seen = {}

    def handler(req):
        seen["req"] = req
        return httpx.Response(200, json={})

    make(handler).delete_all()
    req = seen["req"]
    assert req.method == "POST"
    assert str(req.url) == BASE + "/vectors/delete"
    assert json.loads(req.content) == {"deleteAll": True, "namespace": "default"}


def test_delete_all_treats_404_as_empty():
    make(lambda req: httpx.Response(404, json={"message": "Namespace not found"})).delete_all()


def test_delete_treats_404_as_gone():
    make(lambda req: httpx.Response(404, json={"message": "Namespace not found"})).delete(["a"])


def test_delete_all_still_raises_on_500():
    import pytest

    with pytest.raises(httpx.HTTPStatusError):
        make(lambda req: httpx.Response(500, json={})).delete_all()


def test_no_connector_id_is_baked_in():
    src = open(memory_module.__file__, encoding="utf-8").read()
    import re
    assert not re.search(r"gateway/pinecone/[A-Za-z0-9_-]{8,}", src)  # only <connector-id>
    assert not hasattr(memory_module, "DEFAULT_BASE_URL")


def test_unconfigured_memory_fails_clearly():
    m = Memory(None, httpx.Client(transport=httpx.MockTransport(
        lambda req: pytest.fail("no request should be sent"))))
    for call in (m.delete_all, lambda: m.search("x"), lambda: m.upsert([{"_id": "a"}]),
                 lambda: m.delete(["a"])):
        with pytest.raises(MemoryNotConfigured, match="REWIND_PINECONE_URL"):
            call()
