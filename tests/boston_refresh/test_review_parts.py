from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from smart_prototype.boston_refresh import review


@pytest.mark.parametrize("count", [0, 2, 5])
def test_parts_keep_all_rows_links_types_and_headers(
    tmp_path: Path, monkeypatch, count
) -> None:
    assert review.REVIEW_SHEET_ROWS <= 65_530
    monkeypatch.setattr(review, "REVIEW_SHEET_ROWS", 2)
    rows = [
        {
            "id": f"=source-{i}",
            "latitude": 42.3 + i / 100,
            "street_view": f"https://example.org/{i}",
        }
        for i in range(count)
    ]
    workbook = Workbook(write_only=True)
    parts = review.append_review_sheet(
        workbook, "Policy conflicts", ["id", "latitude", "street_view"], rows
    )
    path = tmp_path / "review.xlsx"
    workbook.save(path)
    review.validate_review_workbook(path, parts)
    saved = load_workbook(path)
    actual = []
    for sheet in saved:
        assert sheet.freeze_panes == "A2"
        assert sheet.max_row <= 3
        assert sheet.auto_filter.ref == f"A1:C{sheet.max_row}"
        assert [cell.value for cell in sheet[1]] == ["id", "latitude", "street_view"]
        for cells in sheet.iter_rows(min_row=2):
            assert cells[0].data_type == "s"
            assert isinstance(cells[1].value, float)
            assert cells[2].hyperlink.target == cells[2].value
            actual.append(
                dict(
                    zip(
                        ["id", "latitude", "street_view"],
                        [c.value for c in cells],
                        strict=True,
                    )
                )
            )
    saved.close()
    assert len(actual) == len(rows)
    for saved_row, source in zip(actual, rows, strict=True):
        assert saved_row["id"] == source["id"]
        assert saved_row["street_view"] == source["street_view"]
        assert saved_row["latitude"] == pytest.approx(source["latitude"], abs=1e-12)
    assert sum(p["data_rows"] for p in parts) == count
    assert [p["sheet"] for p in parts] == (
        ["Policy conflicts"]
        if count <= 2
        else [f"Policy conflicts {i + 1}" for i in range((count + 1) // 2)]
    )


@pytest.mark.parametrize("defect", ["rows", "links", "formula"])
def test_saved_workbook_validation_rejects_loss_and_formulas(
    tmp_path: Path, defect
) -> None:
    workbook = Workbook(write_only=True)
    parts = review.append_review_sheet(
        workbook,
        "Evidence",
        ["id", "street_view"],
        [{"id": "a", "street_view": "https://example.org"}],
    )
    path = tmp_path / "review.xlsx"
    workbook.save(path)
    if defect == "rows":
        parts[0]["data_rows"] += 1
    elif defect == "links":
        parts[0]["links"] += 1
    else:
        saved = load_workbook(path)
        saved.active["A2"] = "=1+1"
        saved.save(path)
        saved.close()
    with pytest.raises(ValueError):
        review.validate_review_workbook(path, parts)
