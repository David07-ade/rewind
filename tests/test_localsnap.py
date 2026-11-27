import threading
from pathlib import Path

import pytest

from rewind.localsnap import LocalSnapshots

TOP = ["inbox", "filed", "trash", "journal", "state"]


def mk(tmp_path):
    root = tmp_path / "ws"
    for d in TOP:
        (root / d).mkdir(parents=True)
    return root, LocalSnapshots(root, tmp_path / "store", tmp_path / "cas")


def tree(root: Path):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_round_trip(tmp_path):
    root, s = mk(tmp_path)
    (root / "inbox/a.txt").write_text("A")
    (root / "filed/x/y").mkdir(parents=True)
    (root / "filed/x/y/b.txt").write_text("B")
    (root / "state/pos.json").write_text("{}")
    (root / "state/blobs").mkdir()
    (root / "state/blobs/abc").write_bytes(b"blob")
    before = tree(root)
    v = s.checkpoint("one")
    (root / "inbox/a.txt").write_text("changed")
    (root / "inbox/new.txt").write_text("n")
    (root / "filed/x/y/b.txt").unlink()
    (root / "filed/z").mkdir()
    (root / "filed/z/q.txt").write_text("q")
    (root / "state/blobs/abc").unlink()
    s.restore(v)
    assert tree(root) == before
    assert not (root / "filed/z").exists()
    for d in TOP:
        assert (root / d).is_dir()


def test_empty_dirs_removed_top_kept(tmp_path):
    root, s = mk(tmp_path)
    v = s.checkpoint("empty")
    (root / "filed/a/b").mkdir(parents=True)
    (root / "filed/a/b/f").write_text("1")
    s.restore(v)
    assert not (root / "filed/a").exists()
    assert all((root / d).is_dir() for d in TOP)


def test_ids_and_list(tmp_path):
    root, s = mk(tmp_path)
    a = s.checkpoint("c1")
    b = s.checkpoint("c2")
    assert (a, b) == ("v1", "v2")
    lst = s.list()
    assert lst[0]["id"] == "Current"
    assert [c["id"] for c in lst[1:]] == ["v2", "v1"]
    for c in lst[1:]:
        assert set(c) == {"id", "create_time", "comment"}
        assert len(c["create_time"]) == 27 and c["create_time"].endswith("Z")
    assert lst[1]["comment"] == "c2"
    assert lst[1]["create_time"] >= lst[2]["create_time"]


def test_ids_continue_across_instances(tmp_path):
    root, s = mk(tmp_path)
    s.checkpoint("a")
    s2 = LocalSnapshots(root, tmp_path / "store", tmp_path / "cas")
    assert s2.checkpoint("b") == "v2"


def test_restore_never_touches_outside(tmp_path):
    root, s = mk(tmp_path)
    (tmp_path / "other.txt").write_text("keep")
    (tmp_path / "ws2").mkdir()
    (tmp_path / "ws2/f").write_text("keep2")
    (root / "inbox/a").write_text("A")
    v = s.checkpoint("x")
    (root / "inbox/a").write_text("B")
    s.restore(v)
    assert (tmp_path / "other.txt").read_text() == "keep"
    assert (tmp_path / "ws2/f").read_text() == "keep2"


def test_dedup(tmp_path):
    root, s = mk(tmp_path)
    (root / "inbox/a").write_text("same")
    (root / "inbox/b").write_text("same")
    s.checkpoint("1")
    s.checkpoint("2")
    assert len([p for p in (tmp_path / "cas").iterdir() if p.is_file()]) == 1


def test_unknown_id(tmp_path):
    root, s = mk(tmp_path)
    with pytest.raises(KeyError):
        s.restore("v9")
    with pytest.raises(KeyError):
        s.restore("../x")


def test_concurrent_checkpoints(tmp_path):
    root, s = mk(tmp_path)
    (root / "inbox/a").write_text("A")
    ids = []

    def go():
        ids.append(s.checkpoint("t"))

    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(ids) == sorted(f"v{i}" for i in range(1, 9))


def test_conflict_file_replaces_dir(tmp_path):
    root, s = mk(tmp_path)
    (root / "filed/x").write_text("file")
    v = s.checkpoint("a")
    (root / "filed/x").unlink()
    (root / "filed/x").mkdir()
    (root / "filed/x/inner").write_text("i")
    s.restore(v)
    assert (root / "filed/x").is_file() and (root / "filed/x").read_text() == "file"


def test_conflict_dir_replaces_file(tmp_path):
    root, s = mk(tmp_path)
    (root / "filed/a").mkdir()
    (root / "filed/a/b").write_text("deep")
    v = s.checkpoint("a")
    (root / "filed/a/b").unlink()
    (root / "filed/a").rmdir()
    (root / "filed/a").write_text("now a file")
    s.restore(v)
    assert (root / "filed/a/b").read_text() == "deep"


GOOD = "a" * 64


@pytest.mark.parametrize("rel,sha", [
    ("../evil", "ok"), ("/abs/evil", "ok"), ("inbox/../../evil", "ok"),
    ("inbox/new", "zz"), ("inbox/new", GOOD),
])
def test_tampered_manifest_writes_nothing(tmp_path, rel, sha):
    import hashlib
    import json
    root, s = mk(tmp_path)
    (root / "inbox/keep").write_text("K")
    v = s.checkpoint("t")
    if sha == "ok":
        sha = hashlib.sha256(b"K").hexdigest()
    p = tmp_path / "store" / "1.json"
    d = json.loads(p.read_text())
    d["tree"][rel] = sha
    p.write_text(json.dumps(d))
    (root / "inbox/keep").write_text("changed")
    (root / "inbox/extra").write_text("x")
    before = tree(root)
    with pytest.raises(ValueError):
        s.restore(v)
    assert tree(root) == before
    assert not (tmp_path / "evil").exists()


def test_corrupt_blob_rejected(tmp_path):
    root, s = mk(tmp_path)
    (root / "inbox/f").write_text("orig")
    v = s.checkpoint("c")
    next((tmp_path / "cas").iterdir()).write_bytes(b"tampered")
    (root / "inbox/f").write_text("mine")
    with pytest.raises(ValueError):
        s.restore(v)
    assert (root / "inbox/f").read_text() == "mine"


def test_corrupt_manifest(tmp_path):
    root, s = mk(tmp_path)
    s.checkpoint("a")
    s.checkpoint("b")
    (tmp_path / "store/2.json").write_text("{not json")
    assert [c["id"] for c in s.list()[1:]] == ["v1"]
    with pytest.raises(KeyError):
        s.restore("v2")


def test_symlinks_skipped(tmp_path):
    import json
    root, s = mk(tmp_path)
    (tmp_path / "secret").write_text("S")
    try:
        (root / "inbox/link").symlink_to(tmp_path / "secret")
    except OSError:
        pytest.skip("symlinks unavailable")
    s.checkpoint("x")
    assert "inbox/link" not in json.loads((tmp_path / "store/1.json").read_text())["tree"]


def test_two_instances_race(tmp_path):
    root, s1 = mk(tmp_path)
    s2 = LocalSnapshots(root, tmp_path / "store", tmp_path / "cas")
    (root / "inbox/a").write_text("A")
    ids = []

    def go(s):
        for _ in range(5):
            ids.append(s.checkpoint("t"))

    ts = [threading.Thread(target=go, args=(s,)) for s in (s1, s2, s1, s2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(set(ids)) == 20 == len(s1.list()) - 1


def test_unreadable_file_propagates(tmp_path, monkeypatch):
    root, s = mk(tmp_path)
    (root / "inbox/a").write_text("A")
    real = Path.read_bytes

    def boom(self):
        if self.name == "a":
            raise PermissionError("no")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", boom)
    with pytest.raises(PermissionError):
        s.checkpoint("x")
    assert not list((tmp_path / "store").glob("*.json"))


def test_manifest_atomic_and_fallback(tmp_path, monkeypatch):
    import os as _os
    root, s = mk(tmp_path)
    (root / "inbox/a").write_text("A")
    s.checkpoint("one")
    assert [p.name for p in (tmp_path / "store").iterdir()] == ["1.json"]

    def nolink(*a, **k):
        raise PermissionError("no links")

    monkeypatch.setattr(_os, "link", nolink)
    assert s.checkpoint("two") == "v2"
    assert sorted(p.name for p in (tmp_path / "store").iterdir()) == ["1.json", "2.json"]
    assert [c["id"] for c in s.list()[1:]] == ["v2", "v1"]
