import threading

from rewind.activity import NULL, Activity, of


def test_lifecycle_and_cap():
    a = Activity()
    assert a.snapshot() == {"id": 0, "op": None, "state": "idle", "steps": []}
    first = a.start("Sorting")
    assert a.snapshot()["id"] == first
    for i in range(60):
        a.step("move", f"m{i}", path=f"filed/{i}")
    s = a.snapshot()
    assert s["op"] == "Sorting" and s["state"] == "running"
    assert len(s["steps"]) == 40 and s["steps"][-1]["text"] == "m59"
    assert set(s["steps"][0]) == {"t", "stage", "text", "path"}
    a.done("ok")
    s = a.snapshot()
    assert s["state"] == "done" and s["steps"][-1] == {**s["steps"][-1], "stage": "done", "text": "ok"}
    again = a.start("Again")
    assert again != first and a.snapshot()["id"] == again  # a new op: a new id, so the UI starts a new card
    assert a.snapshot()["steps"] == []
    a.fail("boom")
    s = a.snapshot()
    assert s["state"] == "failed" and s["steps"][-1]["text"] == "boom"


def test_path_omitted_and_timestamp_iso():
    a = Activity()
    a.start("x")
    a.step("read", "r")
    st = a.snapshot()["steps"][0]
    assert "path" not in st and "T" in st["t"]


def test_thread_safe_and_null():
    a = Activity()
    a.start("x")
    ts = [threading.Thread(target=lambda: [a.step("read", "r") for _ in range(50)]) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(a.snapshot()["steps"]) == 40
    NULL.step("read", "x")
    assert of(object()) is NULL and of(type("D", (), {"activity": a})()) is a
