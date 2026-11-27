from datetime import date

from rewind.calendar import briefing_items, build_ics

ROW = {"_id": "doc-1", "title": "Electric bill", "amount": "86.40 USD",
       "due_date": "2026-12-09", "path": "filed/Bills/x.pdf"}


def test_build_ics_has_event_alarm_and_crlf():
    ics = build_ics([ROW], "20261125T000000Z")
    assert "\r\n" in ics and "\n" not in ics.replace("\r\n", "")
    lines = ics.split("\r\n")
    assert lines[0] == "BEGIN:VCALENDAR"
    for want in ("VERSION:2.0", "PRODID:-//Rewind//EN", "BEGIN:VEVENT", "UID:doc-1@rewind",
                 "DTSTAMP:20261125T000000Z", "DTSTART;VALUE=DATE:20261209",
                 "SUMMARY:Due: Electric bill — 86.40 USD", "DESCRIPTION:filed/Bills/x.pdf",
                 "BEGIN:VALARM", "TRIGGER:-P3D", "ACTION:DISPLAY", "END:VEVENT", "END:VCALENDAR"):
        assert want in lines, want


def test_ics_summary_without_amount():
    row = {k: v for k, v in ROW.items() if k != "amount"}
    assert "SUMMARY:Due: Electric bill\r\n" in build_ics([row], "S")


def test_ics_escapes_commas_semicolons():
    row = dict(ROW, title="Rent, July; final\\notice")
    ics = build_ics([row], "S")
    assert "SUMMARY:Due: Rent\\, July\\; final\\\\notice" in ics


def test_ics_folds_long_lines():
    row = dict(ROW, title="x" * 200)
    for line in build_ics([row], "S").split("\r\n"):
        assert len(line.encode("utf-8")) <= 75


def test_briefing_items_overdue_and_14_day_window():
    rows = [dict(ROW, _id="a", due_date="2026-11-20"),
            dict(ROW, _id="b", due_date="2026-12-09"),
            dict(ROW, _id="c", due_date="2026-12-10"),
            dict(ROW, _id="d", due_date="2026-11-25")]
    out = briefing_items(rows, date(2026, 11, 25))
    assert [r["_id"] for r in out["overdue"]] == ["a"]
    assert [r["_id"] for r in out["soon"]] == ["d", "b"]
