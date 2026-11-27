import threading
import time
from datetime import date

import pytest
from fastapi.testclient import TestClient

from fakes import FakeSprite, make_deps
from rewind.app import create_app
from rewind.state import read_pos, save_manifest

MANIFEST = {
    "doc-1": {"_id": "doc-1", "title": "Electric bill", "party": "Power Co", "amount": "86.40 USD",
              "due_date": "2026-12-09", "path": "filed/Bills/x.pdf"},
    "doc-2": {"_id": "doc-2", "title": "Old invoice", "party": "Acme", "due_date": "2026-11-20",
              "path": "filed/Bills/y.pdf"},
}


@pytest.fixture
def root(tmp_path):
    for d in ("inbox", "filed", "journal", "state"):
        (tmp_path / d).mkdir()
    return tmp_path


def cal_client(root, manifest=MANIFEST, run_claude=None, gate=None):
    save_manifest(root, dict(manifest))
    sprite = FakeSprite(root)
    deps = make_deps(sprite=sprite)
    if gate is not None:
        deps.checkpoint = lambda comment: (gate.wait(5), sprite.checkpoint(comment))[1]
    if run_claude:
        deps.run_claude = run_claude
    app = create_app(root, deps, restore_delay=0, sync_on_start=False,
                     today=lambda: date(2026, 11, 25))
    return TestClient(app), sprite


def test_calendar_chat_creates_checkpoint_and_file(root):
    c, sprite = cal_client(root)
    r = c.post("/chat", json={"message": "Make calendar reminders"}).json()
    assert r["kind"] == "calendar"
    assert "2 reminders" in r["reply"] and "/download?path=filed/deadlines.ics" in r["reply"]
    assert sprite.comments() == ["rw|calendar|0|Made a calendar with 2 reminders"]
    assert read_pos(root) == 1
    data = (root / "filed" / "deadlines.ics").read_bytes()
    assert b"DTSTART;VALUE=DATE:20261209\r\n" in data and b"TRIGGER:-P3D" in data
    dl = c.get("/download", params={"path": "filed/deadlines.ics"})
    assert dl.status_code == 200 and dl.content == data


def test_calendar_with_no_deadlines_takes_no_checkpoint(root):
    c, sprite = cal_client(root, manifest={})
    r = c.post("/chat", json={"message": "make a calendar"}).json()
    assert r["reply"] == "No deadlines yet — sort some documents first."
    assert sprite.comments() == [] and read_pos(root) == 0
    assert not (root / "filed" / "deadlines.ics").exists()


def test_calendar_refused_while_another_action_runs(root):
    gate = threading.Event()
    c, sprite = cal_client(root, gate=gate)
    t = threading.Thread(target=lambda: c.post("/chat", json={"message": "make a calendar"}))
    t.start()
    time.sleep(0.3)
    r = c.post("/chat", json={"message": "make a calendar"}).json()
    gate.set()
    t.join()
    assert r["kind"] == "busy"
    assert sprite.comments() == ["rw|calendar|0|Made a calendar with 2 reminders"]


def test_briefing_phrased_by_claude(root):
    c, sprite = cal_client(root, run_claude=lambda p: "Pay Power Co soon.")
    r = c.post("/chat", json={"message": "What needs my attention?"}).json()
    assert r == {"reply": "Pay Power Co soon.", "kind": "briefing"}
    assert sprite.comments() == []


def test_briefing_falls_back_when_claude_fails(root):
    def boom(p):
        raise RuntimeError("x")

    c, _ = cal_client(root, run_claude=boom)
    r = c.post("/chat", json={"message": "what's due"}).json()
    assert r["kind"] == "briefing"
    assert "Overdue" in r["reply"] and "Old invoice" in r["reply"] and "Electric bill" in r["reply"]
    assert r["reply"].count("\n- ") == 2


def test_briefing_nothing_urgent(root):
    c, _ = cal_client(root, manifest={})
    r = c.post("/chat", json={"message": "brief me"}).json()
    assert r["reply"] == "Nothing urgent — no deadlines in the next 14 days."


def test_download_refuses_paths_outside_filed(root):
    (root / "state").mkdir(exist_ok=True)
    (root / "inbox" / "x").write_text("secret")
    c, _ = cal_client(root)
    for p in ("../state/index.json", "inbox/x", "filed/../state/index.json",
              "filed/missing.txt", "/etc/passwd"):
        assert c.get("/download", params={"path": p}).status_code == 404, p


def test_calendar_no_rows_clears_busy_flag(root):
    c, _ = cal_client(root, manifest={})
    for _ in range(2):
        assert c.post("/chat", json={"message": "make a calendar"}).json()["kind"] == "calendar"
