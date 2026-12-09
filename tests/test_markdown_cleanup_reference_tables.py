"""Tests for ``fix_reference_tables`` in ``app.markdown_cleanup`` and the
table-row guard in ``strip_headers_footers``."""

from __future__ import annotations

from app.markdown_cleanup import fix_reference_tables, strip_headers_footers


def _table(*rows: str) -> str:
    return "\n".join(rows)


def test_blank_header_named_for_reference_table():
    md = _table(
        "|      |        |    |           |",
        "|------|--------|----|-----------|",
        "| file | Byte[] |    | Filecontent |",
        "| cid  | String | 8  | Company   |",
    )
    out, changes, _ = fix_reference_tables(md)
    assert changes == 1
    header = [c.strip() for c in out.splitlines()[0].strip("|").split("|")]
    assert header == ["Field", "Datatype", "Size", "Comment"]


def test_blank_header_named_for_enum_table():
    md = _table("|     |     |", "|-----|-----|", "| 0   | not blocked |", "| 1   | blocked |")
    out, _, _ = fix_reference_tables(md)
    assert out.splitlines()[0].startswith("| Value")


def test_datatype_casing_is_canonicalised():
    md = _table(
        "| Field | Datatype | Size | Comment |",
        "|-------|----------|------|---------|",
        "| uac   | int      |      | User Access Code |",
        "| vat   | byte     |      | VAT code |",
    )
    out, changes, warnings = fix_reference_tables(md)
    assert changes == 1 and not warnings
    assert "| Int " in out and "| Byte " in out


def test_size_text_moved_to_comment_and_reported():
    md = _table(
        "| Inputfield | Datatype | Size | Comment |",
        "|------------|----------|------|---------|",
        "| invnumber  | Int      | Invoice log number |  |",
    )
    out, _, warnings = fix_reference_tables(md)
    row = [c.strip() for c in out.splitlines()[2].strip("|").split("|")]
    assert row == ["invnumber", "Int", "", "Invoice log number"]
    assert any("Size to Comment" in w for w in warnings)


def test_unknown_datatype_is_warned_not_changed():
    md = _table(
        "| Field | Datatype | Size | Comment |",
        "|-------|----------|------|---------|",
        "| foramount | Decmal | 28,8 | Foreign amount |",
        "| ledgerType | PersonEnumType | | 1) |",
    )
    out, changes, warnings = fix_reference_tables(md)
    assert changes == 0 and out == md
    assert warnings == ["unknown datatype 'Decmal' for field 'foramount'"]


def test_non_reference_tables_untouched():
    md = _table("| Type | Comment |", "|------|---------|", "| Articles | changes |")
    assert fix_reference_tables(md) == (md, 0, [])


def test_header_footer_strip_keeps_repeated_table_rows():
    row = "| id | String | 20 | Article Id |"
    md = "\n\n".join(
        _table("| Field | Datatype | Size | Comment |", "|---|---|---|---|", row)
        for _ in range(4)
    )
    out, removed = strip_headers_footers(md)
    assert removed == 0 and out.count(row) == 4


# --- Word tables without a header-row flag ---------------------------------


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def test_title_row_promoted_to_blank_header():
    md = _table(
        "|  |  |",
        "| --- | --- |",
        "| Type | Comment |",
        "| Articles | Notifications on change |",
        "|  |  |",
    )
    out, changes, _ = fix_reference_tables(md)
    lines = out.splitlines()
    assert changes == 1
    assert _cells(lines[0]) == ["Type", "Comment"]
    assert _cells(lines[2]) == ["Articles", "Notifications on change"]
    assert len(lines) == 3  # trailing empty row dropped


def test_reference_title_row_kept_once_with_inputfield():
    md = _table(
        "|  |  |  |  |",
        "| --- | --- | --- | --- |",
        "| Inputfield | Datatype | Size | Comment |",
        "| accountnumber | String | 6 | Account number |",
        "|  |  |  |  |",
    )
    out, _, _ = fix_reference_tables(md)
    lines = out.splitlines()
    assert _cells(lines[0]) == ["Inputfield", "Datatype", "Size", "Comment"]
    assert [_cells(l)[0] for l in lines[2:]] == ["accountnumber"]


def test_data_first_row_not_promoted():
    md = _table("|  |  |", "| --- | --- |", "| 0 | Off |", "| 1 | On |")
    out, _, _ = fix_reference_tables(md)
    assert _cells(out.splitlines()[0]) == ["Value", "Comment"]
    assert _cells(out.splitlines()[2]) == ["0", "Off"]


def test_inner_empty_rows_kept():
    md = _table(
        "| Field | Datatype | Comment |",
        "|---|---|---|",
        "| data: |  |  |",
        "| id | String | Id |",
        "|  |  |  |",
        "| page | Int | Page |",
        "|  |  |  |",
    )
    out, _, _ = fix_reference_tables(md)
    rows = [_cells(l)[0] for l in out.splitlines()[2:]]
    assert rows == ["data:", "id", "", "page"]


def test_header_footer_strip_respects_min_repeats():
    md = "\n\n".join(["Parameters:", "x"] * 3)
    assert strip_headers_footers(md, min_repeats=100) == (md, 0)
    assert strip_headers_footers(md)[1] == 3
