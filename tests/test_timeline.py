from rewind.timeline import build_timeline, format_comment


def cps(*comments):
    out = [{"id": "Current", "create_time": "2026-11-25T20:00:00.000000000Z", "is_auto": False}]
    for i, c in enumerate(comments, start=1):
        d = {"id": f"v{i}", "create_time": f"2026-11-25T10:{i:02d}:00.000000000Z"}
        if c is not None:
            d["comment"] = c
        out.append(d)
    return list(reversed(out))  # newest first, like sprite-env


def test_format_comment_sanitizes_and_trims():
    assert format_comment("upload", 0, "a|b\nc") == "rw|upload|0|a/b c"
    assert len(format_comment("sort", 1, "x" * 200)) == len("rw|sort|1|") + 80


def test_ignores_checkpoints_before_latest_deploy_and_foreign_comments():
    t = build_timeline(cps(
        "rw|upload|0|old", "rewind: deployed", "rw|upload|0|Added 2",
        "rewind: claude token set", "pre-restore 2026-11-25 14:02:39 +0000 UTC",
        "rw|bad|x|y", None, "rw|sort|1|Sorted 2",
    ))
    assert [p.pos for p in t.points] == [0, 1]
    assert t.get(0).action == "Added 2"
    assert t.get(0).id == "v3"


def test_linear_actions():
    t = build_timeline(cps("rw|upload|0|Added 8 documents", "rw|sort|1|Sorted 8 documents"))
    assert [p.pos for p in t.points] == [0, 1]
    assert t.get(0).action == "Added 8 documents" and t.get(0).kind == "upload"
    assert t.get(1).action == "Sorted 8 documents"
    assert t.max_pos == 1
    assert t.get(5) is None


def test_mark_captures_latest_state():
    t = build_timeline(cps("rw|upload|0|Added 8 documents", "rw|sort|1|Sorted 8 documents",
                           "rw|mark|2|Before going back"))
    assert [p.pos for p in t.points] == [0, 1, 2]
    assert t.get(2).action is None and t.get(2).kind is None
    assert t.get(2).id == "v3"


def test_new_action_after_going_back_truncates_future():
    t = build_timeline(cps("rw|upload|0|Added 8 documents", "rw|sort|1|Sorted 8 documents",
                           "rw|mark|2|Before going back", "rw|draft|1|Drafted letter"))
    assert [p.pos for p in t.points] == [0, 1]
    assert t.get(1).action == "Drafted letter"
    assert t.max_pos == 1


def test_demo_start_resets():
    t = build_timeline(cps("rw|upload|0|a", "rw|sort|1|b", "rw|draft|2|c", "rw|calendar|3|d",
                           "rw|demo-start|0|Demo start"))
    assert [p.pos for p in t.points] == [0]
    assert t.demo_start().pos == 0 and t.demo_start().id == "v5"


def test_demo_start_found_after_replaced_by_upload():
    t = build_timeline(cps("rw|demo-start|0|Demo start", "rw|upload|0|Added 3"))
    assert t.get(0).id == "v2"
    assert t.demo_start().id == "v1"


def test_demo_start_before_deploy_ignored_and_empty():
    t = build_timeline(cps("rw|demo-start|0|x", "rewind: deployed"))
    assert t.demo_start() is None and t.points == [] and t.max_pos == -1


def test_same_timestamp_tiebreak_by_id_number():
    same = "2026-11-25T10:00:00.000000000Z"
    t = build_timeline([
        {"id": "v10", "create_time": same, "comment": "rw|sort|1|new"},
        {"id": "v9", "create_time": same, "comment": "rw|upload|0|old"},
    ])
    assert [p.pos for p in t.points] == [0, 1]
