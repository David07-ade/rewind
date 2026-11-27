from pathlib import Path

from rewind.extract import DocInfo
import pytest

from rewind.filing import deadline_rows, filed_path, format_amount, write_deadlines


def make_info(**overrides) -> DocInfo:
    base = dict(
        category="Bills", date="2026-10-03", party="City Water",
        title="October bill", amount=54.2, currency="USD",
        due_date="2026-10-20", summary="Monthly water bill.",
    )
    base.update(overrides)
    return DocInfo(**base)


def test_filed_path_format(tmp_path: Path):
    root = tmp_path
    src = tmp_path / "scan-0001.pdf"
    out = filed_path(root, make_info(), src)
    assert out == root / "filed" / "Bills" / "2026-10-03_city-water_october-bill.pdf"
    assert not out.parent.exists()  # only computes, never creates dirs


def test_filed_path_collision_suffix(tmp_path: Path):
    root = tmp_path
    src = tmp_path / "scan-0002.pdf"
    existing = root / "filed" / "Bills" / "2026-10-03_city-water_october-bill.pdf"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"old")
    out = filed_path(root, make_info(), src)
    assert out == root / "filed" / "Bills" / "2026-10-03_city-water_october-bill-2.pdf"
    assert not out.exists()

    # second collision goes to -3
    out.write_bytes(b"old2")
    out3 = filed_path(root, make_info(), src)
    assert out3.name == "2026-10-03_city-water_october-bill-3.pdf"


def test_none_goes_to_needs_review(tmp_path: Path):
    root = tmp_path
    src = tmp_path / "mystery doc.PDF"
    out = filed_path(root, None, src)
    assert out == root / "filed" / "Other" / "needs-review" / "mystery doc.PDF"

    existing = out
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"x")
    out2 = filed_path(root, None, src)
    assert out2 == root / "filed" / "Other" / "needs-review" / "mystery doc-2.PDF"


def test_slug_truncates_40(tmp_path: Path):
    root = tmp_path
    src = tmp_path / "a.pdf"
    long_title = "Quarterly report for the north region and all subsidiaries overall"
    out = filed_path(root, make_info(title=long_title), src)
    slug = out.name.split("_", 2)[2][: -len(".pdf")]
    assert len(slug) <= 40
    assert not slug.endswith("-")
    assert slug == "quarterly-report-for-the-north-region-an"

    # cut lands right after a dash: the trailing dash must be stripped
    out2 = filed_path(root, make_info(title="a" * 39 + " bcdef"), src)
    assert out2.name == "2026-10-03_city-water_" + "a" * 39 + ".pdf"


def test_slug_empty_becomes_unknown_and_missing_date_undated(tmp_path: Path):
    root = tmp_path
    src = tmp_path / "a.pdf"
    out = filed_path(root, make_info(date=None, party="!!!", title="   "), src)
    assert out.name == "undated_unknown_unknown.pdf"


def test_format_amount():
    assert format_amount(1234.5, "USD") == "1,234.50 USD"
    assert format_amount(3, None) == "3.00"
    assert format_amount(None, "USD") == ""


def test_filed_path_refuses_to_escape_filed(tmp_path: Path):
    with pytest.raises(ValueError):
        filed_path(tmp_path, make_info(date="../../x"), tmp_path / "a.pdf")


def test_deadline_rows_from_manifest_sorted_by_due_then_path():
    m = {"1": {"_id": "1", "due_date": "2026-12-01", "path": "filed/b.pdf"},
         "2": {"_id": "2", "path": "filed/none.pdf"},
         "3": {"_id": "3", "due_date": "2026-12-01", "path": "filed/a.pdf"},
         "4": {"_id": "4", "due_date": "2026-06-30", "path": "filed/z.pdf"}}
    assert [r["_id"] for r in deadline_rows(m)] == ["4", "3", "1"]


def test_write_deadlines_from_rows(tmp_path: Path):
    rows = [{"title": "March bill", "party": "Gas Co", "amount": "40.00 USD",
             "due_date": "2026-12-01", "path": "filed/Bills/x.pdf"}]
    out = write_deadlines(tmp_path, rows)
    assert out == tmp_path / "filed" / "deadlines.md"
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "| Due | What | Amount | File |"
    assert lines[2] == "| 2026-12-01 | March bill (Gas Co) | 40.00 USD | Bills/x.pdf |"
