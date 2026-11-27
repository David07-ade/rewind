import time

from fastapi.testclient import TestClient

from fakes import FakeSprite
from rewind import actions
from rewind.actions import NOTHING_MSG, begin, commit, redo, travel, undo
from rewind.app import create_app
from rewind.extract import DocInfo
from rewind.jobs import Deps
from rewind.state import read_pos


class Mem:
    def upsert(self, records): pass
    def delete_all(self): pass
    def delete(self, ids): pass
    def search(self, q, k=5): return []


def deps_for(sprite):
    info = DocInfo(title="Lease", party="Acme Homes", category="lease", date="2026-01-01",
                   amount=None, currency=None, due_date=None, summary="A lease.")
    return Deps(extract=lambda p: info, memory=Mem(), checkpoint=sprite.checkpoint,
                restore=sprite.restore, run_claude=lambda p: "ok",
                list_checkpoints=sprite.list_checkpoints)


def test_begin_commit_advance_pos_and_comment_format(tmp_path):
    sprite = FakeSprite(tmp_path)
    deps = deps_for(sprite)
    assert begin(tmp_path, deps, "upload", "Added 2 documents") == "v1"
    assert read_pos(tmp_path) == 0  # begin alone never moves the position
    commit(tmp_path)
    assert read_pos(tmp_path) == 1
    assert begin(tmp_path, deps, "sort", "Sorted 2 documents") == "v2"
    commit(tmp_path)
    assert read_pos(tmp_path) == 2
    assert sprite.comments() == ["rw|upload|0|Added 2 documents", "rw|sort|1|Sorted 2 documents"]
    assert [p.pos for p in actions.timeline(deps).points] == [0, 1]


def test_upload_then_sort_then_undo_goes_to_before_sort(tmp_path):
    for d in ("inbox", "filed", "journal", "state"):
        (tmp_path / d).mkdir()
    sprite = FakeSprite(tmp_path)
    c = TestClient(create_app(tmp_path, deps_for(sprite), restore_delay=0, sync_on_start=False))
    r = c.post("/upload", files=[("files", ("a.pdf", b"a")), ("files", ("b.pdf", b"b"))])
    assert r.json() == {"saved": ["a.pdf", "b.pdf"]}
    assert c.post("/chat", json={"message": "sort my documents"}).json()["kind"] == "job_started"
    end = time.time() + 5
    while c.get("/status").json()["state"] != "proposal" and time.time() < end:
        time.sleep(0.02)
    token = c.get("/status").json()["proposal"]["token"]
    assert c.post("/apply", json={"token": token, "item_ids": "all"}).json()["kind"] == "applied"
    assert read_pos(tmp_path) == 2
    sort_id = next(cp["id"] for cp in sprite.checkpoints if cp["comment"].startswith("rw|sort|1|"))
    r = c.post("/chat", json={"message": "undo"}).json()
    assert r["kind"] == "travel"
    assert "Sorted 2 documents" in r["reply"]
    end = time.time() + 5
    while not sprite.restored and time.time() < end:
        time.sleep(0.02)
    assert sprite.restored == [sort_id]
    assert sprite.comments()[-1] == "rw|mark|2|Before restoring to “Sorted 2 documents”"
    assert read_pos(tmp_path) == 1


def _two_actions(tmp_path):
    sprite = FakeSprite(tmp_path)
    deps = deps_for(sprite)
    begin(tmp_path, deps, "upload", "Added 2 documents"); commit(tmp_path)
    begin(tmp_path, deps, "sort", "Sorted 2 documents"); commit(tmp_path)
    return sprite, deps


def test_undo_then_redo_returns_to_marked_state(tmp_path):
    sprite, deps = _two_actions(tmp_path)
    assert undo(tmp_path, deps) == "Going back to before “Sorted 2 documents”."
    assert sprite.restored == ["v2"]
    assert read_pos(tmp_path) == 1  # the fake restore put pos.json back
    mark = sprite.checkpoints[-1]
    assert mark["comment"] == "rw|mark|2|Before restoring to “Sorted 2 documents”"
    assert redo(tmp_path, deps) == "Going forward to after “Sorted 2 documents”."
    assert sprite.restored == ["v2", mark["id"]]
    assert read_pos(tmp_path) == 2
    # and back again: the redo's own mark keeps pos 1 reachable
    assert undo(tmp_path, deps) == "Going back to before “Sorted 2 documents”."
    assert read_pos(tmp_path) == 1


def test_undo_twice_reaches_the_start(tmp_path):
    sprite, deps = _two_actions(tmp_path)
    undo(tmp_path, deps)
    assert undo(tmp_path, deps) == "Going back to before “Added 2 documents”."
    assert sprite.restored[-1] == "v1" and read_pos(tmp_path) == 0
    assert undo(tmp_path, deps) == NOTHING_MSG


def test_redo_after_new_action_says_nothing_to_redo(tmp_path):
    sprite, deps = _two_actions(tmp_path)
    undo(tmp_path, deps)
    begin(tmp_path, deps, "draft", "Drafted a letter"); commit(tmp_path)
    n = len(sprite.restored)
    assert redo(tmp_path, deps) == "Nothing to redo."
    assert len(sprite.restored) == n


def test_nothing_to_undo_on_fresh_root(tmp_path):
    sprite = FakeSprite(tmp_path)
    deps = deps_for(sprite)
    assert undo(tmp_path, deps) == NOTHING_MSG == "Nothing to undo yet."
    assert redo(tmp_path, deps) == "Nothing to redo."
    assert sprite.checkpoints == [] and sprite.restored == []


def test_travel_already_there_and_missing(tmp_path):
    sprite, deps = _two_actions(tmp_path)
    undo(tmp_path, deps)  # pos 1, points 0..2
    n = len(sprite.checkpoints)
    assert travel(tmp_path, deps, 1) == "We're already there."
    assert travel(tmp_path, deps, 9) == "That point isn't on the timeline."
    assert len(sprite.checkpoints) == n and sprite.restored == ["v2"]


def test_travel_jumps_several_points(tmp_path):
    sprite, deps = _two_actions(tmp_path)
    assert travel(tmp_path, deps, 0) == "Going back to before “Added 2 documents”."
    assert read_pos(tmp_path) == 0
    assert travel(tmp_path, deps, 2) == "Going forward to after “Sorted 2 documents”."
    assert read_pos(tmp_path) == 2


def test_travel_to_a_named_checkpoint_names_it(tmp_path):
    sprite = FakeSprite(tmp_path)
    deps = deps_for(sprite)
    begin(tmp_path, deps, "upload", "Added 2 documents"); commit(tmp_path)
    begin(tmp_path, deps, "checkpoint", "Before cleanup"); commit(tmp_path)
    begin(tmp_path, deps, "sort", "Sorted 2 documents"); commit(tmp_path)
    # pos 1 is the checkpoint's own point: no files changed there, so it *is* the checkpoint
    assert travel(tmp_path, deps, 1) == "Going back to your checkpoint “Before cleanup”."
    assert travel(tmp_path, deps, 2) == "Going forward to your checkpoint “Before cleanup”."
    # the point right after a checkpoint holds the same files, so it is named the same way
    assert travel(tmp_path, deps, 3) == "Going forward to after “Sorted 2 documents”."
    assert travel(tmp_path, deps, 2) == "Going back to your checkpoint “Before cleanup”."
    assert travel(tmp_path, deps, 0) == "Going back to before “Added 2 documents”."


def test_travel_when_listing_fails_is_friendly(tmp_path):
    sprite, deps = _two_actions(tmp_path)

    def bad():
        raise RuntimeError("bad output")

    deps.list_checkpoints = bad
    assert travel(tmp_path, deps, 0) == actions.TIMELINE_ERROR
    assert sprite.restored == []


def test_new_action_after_going_back_starts_a_branch(tmp_path):
    sprite, deps = _two_actions(tmp_path)
    undo(tmp_path, deps)
    begin(tmp_path, deps, "draft", "Drafted a letter"); commit(tmp_path)
    t = actions.timeline(deps, tmp_path)  # the current branch: the old future isn't on it
    assert [p.pos for p in t.points] == [0, 1]
    assert t.get(1).action == "Drafted a letter"
    assert [p.pos for p in actions.timeline(deps).points] == [0, 1, 2]  # branch 1 keeps it


def _three_points(tmp_path, reply):
    sprite = FakeSprite(tmp_path)
    deps = deps_for(sprite)
    deps.run_claude = reply if callable(reply) else (lambda p: reply)
    begin(tmp_path, deps, "upload", "Added 2 documents")
    commit(tmp_path)
    begin(tmp_path, deps, "sort", "Sorted 2 documents")
    commit(tmp_path)
    return sprite, deps


import pytest


@pytest.mark.parametrize("reply,expected", [
    ('{"pos": 0}', 0),
    ('Sure! {"pos": 1} there', None),   # 1 is the current point
    ('{"pos": 7}', None),               # not on the timeline
    ('{"pos": null}', None),
    ('{"pos": "0"}', None),
    ('{"pos": true}', None),
    ('no idea', None),
    ('', None),
])
def test_pick_point_validates_and_rejects_current_and_junk(tmp_path, reply, expected):
    sprite, deps = _three_points(tmp_path, reply)
    assert actions.pick_point("go back to the upload", deps, 1) == expected


def test_pick_point_prompt_has_timeline_json_lines(tmp_path):
    seen = []
    sprite, deps = _three_points(tmp_path, lambda p: seen.append(p) or '{"pos": 0}')
    actions.pick_point("go back", deps, 1)
    assert '{"pos": 0, "action": "Added 2 documents"' in seen[0]
    assert "go back" in seen[0]


def test_pick_point_claude_failure_is_none(tmp_path):
    def boom(p):
        raise RuntimeError("x")

    sprite, deps = _three_points(tmp_path, boom)
    assert actions.pick_point("go back", deps, 1) is None


def test_history_fallback_lists_actions(tmp_path):
    def boom(p):
        raise RuntimeError("x")

    sprite, deps = _three_points(tmp_path, boom)
    reply = actions.history(tmp_path, deps)
    assert "Added 2 documents" in reply and "Sorted 2 documents" in reply


def test_history_nothing_yet(tmp_path):
    sprite = FakeSprite(tmp_path)
    assert actions.history(tmp_path, deps_for(sprite)) == actions.NO_HISTORY


def test_history_uses_claude_summary(tmp_path):
    sprite, deps = _three_points(tmp_path, "You uploaded and sorted.")
    assert actions.history(tmp_path, deps) == "You uploaded and sorted."


def test_travel_offer_does_not_restore_until_travel_called(tmp_path):
    for d in ("inbox", "filed", "journal", "state"):
        (tmp_path / d).mkdir()
    sprite, deps = _three_points(tmp_path, '{"pos": 0}')
    c = TestClient(create_app(tmp_path, deps, restore_delay=0, sync_on_start=False))
    r = c.post("/chat", json={"message": "go back to before you uploaded"}).json()
    assert r == {"kind": "travel_offer", "pos": 0, "id": actions.timeline(deps).get(0).id,
                 "reply": "I'll take you back to before “Added 2 documents”. Go?"}
    time.sleep(0.2)
    assert sprite.restored == [] and read_pos(tmp_path) == 2
    assert c.post("/travel", json={"pos": 0}).json()["moving"] is True
    time.sleep(0.3)
    assert sprite.restored


def test_travel_offer_forward_and_unclear(tmp_path):
    for d in ("inbox", "filed", "journal", "state"):
        (tmp_path / d).mkdir()
    sprite, deps = _three_points(tmp_path, '{"pos": 1}')
    from rewind.state import write_pos
    write_pos(tmp_path, 0)
    # current 0, pick 1 -> forward
    offer = actions.travel_offer("take me back", tmp_path, deps)
    assert offer["kind"] == "travel_offer" and offer["pos"] == 1
    assert offer["id"] == actions.timeline(deps).get(1).id
    assert offer["reply"].startswith("I'll take you forward to after “Added 2 documents”")
    deps.run_claude = lambda p: "junk"
    assert actions.travel_offer("take me back", tmp_path, deps) == {
        "kind": "answer", "reply": actions.NO_POINT}


def _limit(p):
    from rewind.limits import ClaudeLimit
    raise ClaudeLimit("hit your limit · resets 7pm")


def test_pick_point_reraises_claude_limit(tmp_path):
    from rewind.limits import ClaudeLimit
    sprite, deps = _three_points(tmp_path, _limit)
    with pytest.raises(ClaudeLimit):
        actions.pick_point("go back", deps, 1)


def test_history_reraises_claude_limit(tmp_path):
    from rewind.limits import ClaudeLimit
    sprite, deps = _three_points(tmp_path, _limit)
    with pytest.raises(ClaudeLimit):
        actions.history(tmp_path, deps)


def test_travel_refuses_a_changed_point(tmp_path):
    sprite, deps = _three_points(tmp_path, "x")
    n = len(sprite.comments())
    assert actions.travel(tmp_path, deps, 0, expect_id="v999") == actions.STALE_POINT
    assert sprite.restored == [] and len(sprite.comments()) == n
    good = actions.timeline(deps).get(0).id
    assert actions.travel(tmp_path, deps, 0, expect_id=good).startswith("Going back")
    assert sprite.restored == [good]
