import hashlib
import threading

import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind import history
from rewind.app import create_app
from rewind.state import save_manifest
from rewind.timeline import activity

SECURITY = {"Content-Security-Policy": "sandbox; frame-ancestors 'self'", "X-Content-Type-Options": "nosniff"}


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed/Bills", "filed/Notes", "journal", "state", "trash/e1"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "filed/Bills/x.pdf").write_bytes(b"%PDF-1.4 x")
    (tmp_path / "filed/Notes/n.md").write_bytes(b"# hi\n")
    (tmp_path / "filed/Notes/loose.txt").write_text("no record", encoding="utf-8")
    save_manifest(tmp_path, {
        "doc-x": {"_id": "doc-x", "title": "Electric bill", "party": "Power Co",
                  "category": "Bills", "date": "2026-11-01", "due_date": "2026-12-09",
                  "amount": "$84.20", "currency": "USD", "amount_value": 84.2,
                  "text": "secret blob of text", "path": "filed/Bills/x.pdf"},
        "doc-n": {"_id": "doc-n", "title": "Notes", "path": "filed/Notes/n.md"},
    })
    return tmp_path


def client(root, checkpoints=None):
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    if checkpoints is not None:
        deps.list_checkpoints = lambda: checkpoints
    app = create_app(root, deps, restore_delay=0, sync_on_start=False)
    return TestClient(app), deps


def test_documents_lists_manifest_and_unrecorded_files(root):
    c, _ = client(root)
    docs = {d["path"]: d for d in c.get("/documents").json()}
    x = docs["filed/Bills/x.pdf"]
    assert x["id"] == "doc-x" and x["title"] == "Electric bill" and x["party"] == "Power Co"
    assert x["amount_value"] == 84.2 and x["currency"] == "USD" and x["due_date"] == "2026-12-09"
    assert x["size"] == len(b"%PDF-1.4 x") and x["mime"] == "application/pdf" and x["updated"]
    assert "text" not in x
    loose = docs["filed/Notes/loose.txt"]
    assert loose["id"] is None and loose["title"] == "loose.txt"
    assert loose["mime"].startswith("text/plain")
    assert docs["filed/Notes/n.md"]["id"] == "doc-n"


def test_preview_inline_types_and_headers(root):
    (root / "filed/p.PNG").write_bytes(b"\x89PNG")
    (root / "filed/j.jpeg").write_bytes(b"\xff\xd8")
    (root / "filed/w.webp").write_bytes(b"RIFF")
    (root / "trash/e1/t.pdf").write_bytes(b"%PDF")
    c, _ = client(root)
    for path, mime in [("filed/Bills/x.pdf", "application/pdf"), ("filed/p.PNG", "image/png"),
                       ("filed/j.jpeg", "image/jpeg"), ("filed/w.webp", "image/webp"),
                       ("filed/Notes/n.md", "text/plain; charset=utf-8"),
                       ("filed/Notes/loose.txt", "text/plain; charset=utf-8"),
                       ("trash/e1/t.pdf", "application/pdf")]:
        r = c.get("/preview", params={"path": path})
        assert r.status_code == 200, path
        assert r.headers["content-type"] == mime, path
        assert r.headers["content-disposition"].startswith("inline")
        assert r.headers["x-content-type-options"] == "nosniff"
        if mime == "application/pdf":
            assert r.headers["content-security-policy"] == "frame-ancestors 'self'"
        else:
            assert r.headers["content-security-policy"] == "sandbox; frame-ancestors 'self'"
    assert c.get("/preview", params={"path": "filed/Notes/n.md"}).text == "# hi\n"


def test_preview_refuses_traversal_nul_outside_roots_and_svg_inline(root):
    (root / "filed/a.svg").write_text("<svg onload=alert(1)/>")
    (root / "filed/a.html").write_text("<script>1</script>")
    (root / "inbox/i.pdf").write_bytes(b"%PDF")
    (root.parent / "outside.txt").write_text("secret")
    c, _ = client(root)
    for path in ["../outside.txt", "filed/../../outside.txt", "filed/../inbox/i.pdf",
                 "inbox/i.pdf", "state/index.json", "filed", "filed/nope.pdf", "",
                 "filed/x\x00.pdf", "/etc/passwd", str(root.parent / "outside.txt")]:
        assert c.get("/preview", params={"path": path}).status_code == 404, repr(path)
    for path in ["filed/a.svg", "filed/a.html"]:
        r = c.get("/preview", params={"path": path})
        assert r.status_code == 200
        assert r.headers["content-disposition"].startswith("attachment")
        assert r.headers["content-type"] == "application/octet-stream"
        for k, v in SECURITY.items():
            assert r.headers[k] == v


def test_preview_refuses_symlink_escape(root):
    outside = root.parent / "sec.txt"
    outside.write_text("secret")
    try:
        (root / "filed/link.txt").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    c, _ = client(root)
    assert c.get("/preview", params={"path": "filed/link.txt"}).status_code == 404


def _blob(root, data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    (root / "state/blobs").mkdir(parents=True, exist_ok=True)
    (root / "state/blobs" / sha).write_bytes(data)
    return sha


def test_blob_unknown_sha_404(root):
    c, _ = client(root)
    assert c.get("/blob/" + "0" * 64, params={"ext": "pdf"}).status_code == 404
    for bad in ["abc", "A" * 64, "g" * 64, "0" * 63, "0" * 65, "..%2Fstate%2Findex.json"]:
        assert c.get("/blob/" + bad, params={"ext": "pdf"}).status_code == 404, bad
    sha = _blob(root, b"%PDF-1.4")
    r = c.get("/blob/" + sha, params={"ext": "pdf"})
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"].startswith("inline")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == "frame-ancestors 'self'"
    # no or non-allow-listed ext: never inline
    for params in ({}, {"ext": "svg"}, {"ext": "html"}, {"ext": "../x"}):
        r = c.get("/blob/" + sha, params=params)
        assert r.status_code == 200
        assert r.headers["content-disposition"].startswith("attachment")
        assert r.headers["content-type"] == "application/octet-stream"


def test_diff_text_and_415_for_binary(root):
    a = _blob(root, b"one\ntwo\nthree\n")
    b = _blob(root, b"one\n2\nthree\nfour\n")
    binary = _blob(root, b"ab\x00cd")
    bad = _blob(root, b"\xff\xfe\xfa")
    c, _ = client(root)
    r = c.get("/diff", params={"a": a, "b": b})
    assert r.status_code == 200
    assert r.json()["lines"] == [
        {"op": "same", "text": "one"}, {"op": "del", "text": "two"},
        {"op": "add", "text": "2"}, {"op": "same", "text": "three"},
        {"op": "add", "text": "four"}]
    assert c.get("/diff", params={"a": a, "b": binary}).status_code == 415
    assert c.get("/diff", params={"a": bad, "b": a}).status_code == 415
    assert c.get("/diff", params={"a": a, "b": "1" * 64}).status_code == 404
    assert c.get("/diff", params={"a": a, "b": "nope"}).status_code == 404


def cp(n, comment, t=None):
    return {"id": f"v{n}", "create_time": t or f"2026-11-25T10:00:{n:02d}Z", "comment": comment}


def test_activity_includes_abandoned_and_restores():
    cps = [
        cp(1, "rewind: deployed abc"),
        cp(2, "rw|upload|0|Added 2 documents"),
        cp(3, "rw|sort|1|Sorted 2 documents"),
        cp(4, "rw|mark|2|Before restoring to “Sorted 2 documents”"),
        cp(5, "rw|draft|1|Drafted a letter"),   # truncates the sort and the mark
        cp(6, "rw|checkpoint|2|Before the move"),
        cp(7, "just a note"),
        cp(8, "rw|trash|3|Moved 1 document to Trash"),
    ]
    cps = list(reversed(cps)) + [cp(0, "rw|upload|0|before deploy", "2026-11-24T00:00:00Z"),
                                 {"id": "Current", "comment": "rw|upload|9|x"}]
    out = activity(cps)
    assert [e["id"] for e in out] == ["v2", "v3", "v4", "v5", "v6", "v8"]  # oldest first
    by = {e["id"]: e for e in out}
    assert by["v2"] == {"id": "v2", "time": "2026-11-25T10:00:02Z", "kind": "upload",
                        "label": "Added 2 documents", "actor": "you", "branch": 1,
                        "abandoned": False}
    assert [by[i]["abandoned"] for i in ("v2", "v3", "v4", "v5", "v6", "v8")] == \
        [False, True, True, False, False, False]
    assert by["v4"]["label"] == "Restored to an earlier point" and by["v4"]["actor"] == "restore"
    assert by["v5"]["actor"] == "ai" and by["v6"]["actor"] == "you" and by["v8"]["actor"] == "you"


def test_activity_newest_mark_is_live_and_actor_map():
    kinds = ["upload", "checkpoint", "restore-files", "trash", "recover", "purge",
             "sort", "draft", "calendar", "organise", "move", "rename", "edit", "revert"]
    cps = [cp(i + 1, f"rw|{k}|0|x") for i, k in enumerate(kinds)]
    actor = {e["kind"]: e["actor"] for e in activity(cps)}
    assert all(actor[k] == "you" for k in kinds[:6])
    assert all(actor[k] == "ai" for k in kinds[6:])
    live = activity([cp(1, "rw|upload|0|a"), cp(2, "rw|sort|1|b"), cp(3, "rw|mark|2|m")])
    assert live[-1]["kind"] == "mark" and live[-1]["abandoned"] is False
    assert activity([]) == []


def test_activity_endpoint_and_listing_failure(root):
    c, deps = client(root, checkpoints=[cp(1, "rw|upload|0|Added 1 document")])
    history.record(root, actor="you", kind="upload", label="Added 1 document",
                   checkpoint="v1", changes=[])
    history.record(root, actor="ai", kind="organise", label="Sorted", checkpoint="v2", changes=[])
    r = c.get("/activity").json()
    assert [e["id"] for e in r["events"]] == ["e2", "e1"]
    assert [e["id"] for e in r["audit"]] == ["v1"]

    def boom():
        raise RuntimeError("sprite-env gone")
    deps.list_checkpoints = boom
    r = c.get("/activity").json()
    assert r["audit"] == [] and len(r["events"]) == 2


def test_document_detail_has_versions(root):
    old, new = _blob(root, b"old"), _blob(root, b"new")
    history.record(root, actor="you", kind="upload", label="Added", checkpoint="v1",
                   changes=[history.Change(None, "filed/Bills/x.pdf", None, old)])
    history.record(root, actor="ai", kind="edit", label="Edited", checkpoint="v2",
                   changes=[history.Change("filed/Bills/x.pdf", "filed/Bills/x.pdf", old, new)])
    c, _ = client(root)
    d = c.get("/documents/doc-x").json()
    assert d["title"] == "Electric bill" and d["related"] == []
    assert [v["sha"] for v in d["versions"]] == [new, old]
    assert d["versions"] == history.versions(root, "filed/Bills/x.pdf")
    assert c.get("/documents/doc-missing").status_code == 404


def test_diff_refuses_too_many_lines(root):
    big = _blob(root, b"a\n" * 501)
    small = _blob(root, b"a\nb\n")
    c, _ = client(root)
    assert c.get("/diff", params={"a": big, "b": small}).status_code == 415
    assert c.get("/diff", params={"a": small, "b": big}).status_code == 415


def test_detail_omits_extracted_text_and_live_organise_not_abandoned(root):
    c, _ = client(root)
    assert "text" not in c.get("/documents/doc-x").json()
    out = activity([cp(1, "rw|upload|0|a"), cp(2, "rw|organise|1|Sorted"),
                    cp(3, "rw|rename|2|r"), cp(4, "rw|edit|3|e"), cp(5, "rw|revert|4|v"),
                    cp(6, "rw|move|5|m")])
    assert [e["abandoned"] for e in out] == [False] * 6


def test_diff_pathological_shapes_fast_and_over_bound_415(root):
    import time
    from rewind.workspace import diff_lines
    nl = chr(10)
    shapes = [
        (nl.join(["a", "b"] * 100), nl.join(x for i, x in enumerate(["a", "b"] * 100) if i % 10)),
        (nl.join(["a"] * 250), nl.join(["a", "a", "b"] * 66)),    # 250 x 198, near the product bound
        (nl.join(["a", "a", "b"] * 80), nl.join(["a"] * 200)),    # 240 x 200
    ]
    for a, b in shapes:
        t = time.time()
        assert diff_lines(a, b) is not None
        assert time.time() - t < 1.5
    assert diff_lines(nl.join(["a"] * 500), nl.join(["a", "a", "b"] * 133)) is None  # product
    assert diff_lines(nl.join(["a"] * 501), "a") is None                             # lines
    ba = _blob(root, nl.join(["a"] * 501).encode())
    bb = _blob(root, b"a")
    c, _ = client(root)
    assert c.get("/diff", params={"a": ba, "b": bb}).status_code == 415


def test_diff_busy_gives_429(root):
    from rewind import workspace
    a, b = _blob(root, b"x" + bytes([10])), _blob(root, b"y" + bytes([10]))
    c, _ = client(root)
    assert workspace._diff_slot.acquire(blocking=False)
    try:
        r = c.get("/diff", params={"a": a, "b": b})
        assert r.status_code == 429 and "already comparing" in r.json()["reply"]
    finally:
        workspace._diff_slot.release()
    assert c.get("/diff", params={"a": a, "b": b}).status_code == 200


def test_trash_proposal_for_picked_paths(root):
    c, _ = client(root)
    r = c.post("/trash-proposal", json={"paths": ["filed/Bills/x.pdf", "filed/Bills/nope.pdf"]})
    assert r.status_code == 200
    p = r.json()["proposal"]
    assert p["kind"] == "trash" and p["actor"] == "you"
    assert [(i["op"], i["path"]) for i in p["items"]] == [("trash", "filed/Bills/x.pdf")]
    assert (root / "filed/Bills/x.pdf").exists()  # nothing moves until approval
    done = c.post("/apply", json={"token": p["token"], "item_ids": "all"}).json()
    assert done["kind"] == "applied" and done["applied"] == ["i1"]
    assert not (root / "filed/Bills/x.pdf").exists()
    [ev] = history.events(root)
    assert (ev["kind"], ev["actor"]) == ("trash", "you")


def test_trash_proposal_refuses_unknown_and_escaping_paths(root):
    c, _ = client(root)
    for paths in (["filed/Bills/nope.pdf"], ["../outside.pdf"], ["inbox/x.pdf"], []):
        r = c.post("/trash-proposal", json={"paths": paths})
        assert r.status_code == 404 and r.json()["kind"] == "error", paths
    assert history.events(root) == []


def test_search_query_length_capped(root):
    c, _ = client(root)
    assert c.get("/search", params={"q": "x" * 501}).status_code == 422
    assert c.get("/search", params={"q": "electric"}).status_code == 200


def test_trash_proposal_caps_list_and_path_length(root):
    c, _ = client(root)
    too_many = ["filed/Bills/x.pdf"] * 51
    assert c.post("/trash-proposal", json={"paths": too_many}).status_code == 422
    assert c.post("/trash-proposal", json={"paths": ["filed/" + "a" * 600]}).status_code == 422
    assert c.post("/trash-proposal", json={"paths": ["filed/Bills/x.pdf"] * 50}).status_code == 200


# ---- sample loader ----

def samples_client(root, samples, sprite=None):
    sprite = sprite or FakeSprite(root)
    deps = make_deps(sprite=sprite)
    app = create_app(root, deps, restore_delay=0, rollback_delay=0, sync_on_start=False,
                     samples_dir=samples)
    return TestClient(app), sprite


def test_load_samples_is_one_upload_action_into_the_inbox(root, tmp_path):
    s = tmp_path / "samples"
    s.mkdir()
    (s / "a.pdf").write_bytes(b"one")
    (s / "b.png").write_bytes(b"two")
    (s / ".hidden").write_bytes(b"x")
    (s / "sub").mkdir()
    c, sprite = samples_client(root, s)
    (root / "inbox/a.pdf").write_bytes(b"already here")
    r = c.post("/load-samples")
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "upload"
    assert "a.pdf" not in body["saved"] and "b.png" in body["saved"]
    assert len(body["saved"]) == 2 and body["reply"] == "I added 2 sample documents to your inbox."
    assert (root / "inbox/a.pdf").read_bytes() == b"already here"  # never overwritten
    assert sprite.comments() == ["rw|upload|0|Added 2 documents"]
    evs = history.events(root)
    assert len(evs) == 1 and (evs[0]["actor"], evs[0]["kind"]) == ("you", "upload")
    assert len(evs[0]["changes"]) == 2


def test_load_samples_missing_or_empty_folder(root, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    for d in (empty, tmp_path / "nope"):
        c, sprite = samples_client(root, d)
        r = c.post("/load-samples")
        assert r.status_code == 404
        assert r.json() == {"reply": "No sample documents are available.", "kind": "error"}
        assert sprite.comments() == [] and history.events(root) == []


def test_load_samples_uses_upload_limits_and_busy_lock(root, tmp_path, monkeypatch):
    from rewind import app as app_module
    s = tmp_path / "samples"
    s.mkdir()
    for i in range(3):
        (s / f"f{i}.txt").write_bytes(b"x")
    (s / "big.bin").write_bytes(b"x" * 20)
    monkeypatch.setattr(app_module, "MAX_FILES", 2)
    monkeypatch.setattr(app_module, "MAX_BYTES", 10)
    c, sprite = samples_client(root, s)
    body = c.post("/load-samples").json()
    assert len(body["saved"]) == 2 and len(body["skipped"]) == 2
    assert any("only 2 files" in x for x in body["skipped"])
    assert any("big.bin" in x for x in body["skipped"])
    assert len(history.events(root)) == 1


def test_load_samples_busy_while_acting(root, tmp_path):
    s = tmp_path / "samples"
    s.mkdir()
    (s / "a.txt").write_bytes(b"x")
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    gate_in, gate_out = threading.Event(), threading.Event()
    real = deps.checkpoint

    def slow(comment):
        gate_in.set()
        gate_out.wait(5)
        return real(comment)

    deps.checkpoint = slow
    c = TestClient(create_app(root, deps, restore_delay=0, rollback_delay=0,
                              sync_on_start=False, samples_dir=s))
    t = threading.Thread(target=lambda: c.post("/load-samples"))
    t.start()
    assert gate_in.wait(5)
    r = c.post("/load-samples")
    gate_out.set()
    t.join()
    assert r.status_code == 409 and r.json()["kind"] == "busy"


def test_extract_workers_is_twelve():
    from rewind import jobs
    assert jobs.EXTRACT_WORKERS == 12


def test_load_samples_is_idempotent(root, tmp_path):
    s = tmp_path / "samples"
    s.mkdir()
    (s / "a.pdf").write_bytes(b"one")
    (s / "b.png").write_bytes(b"two")
    (root / "filed/Bills/moved-a.pdf").write_bytes(b"one")  # already filed under another name
    c, sprite = samples_client(root, s)
    body = c.post("/load-samples").json()
    assert body["saved"] == ["b.png"]
    n = len(sprite.comments())
    r = c.post("/load-samples")
    assert r.status_code == 200
    assert r.json() == {"reply": "Your sample documents are already here.", "kind": "info"}
    assert len(sprite.comments()) == n and len(history.events(root)) == 1
