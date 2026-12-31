from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from shapely.geometry import box

from smart_prototype.boston_refresh.sources import normalize_cartegraph, require_fresh


def test_parent_layer_without_attachments_still_imports_cuts(
    tmp_path: Path, monkeypatch
) -> None:
    from smart_prototype.boston_refresh import sources
    from smart_prototype.boston_refresh.artifacts import read_json
    from smart_prototype.boston_refresh.config import RefreshConfig
    from smart_prototype.boston_refresh.runner import identifier

    parent = {
        "attributes": {
            "globalid": identifier("parent"),
            "objectid": 1,
            "curb_cut": "yes",
            "curb_cut_length": 20,
        },
        "geometry": {"x": -71.06, "y": 42.35},
    }

    class Client:
        def layer_info(self, layer) -> dict:
            return {"hasAttachments": layer == 1, "editingInfo": {"lastEditDate": 1}}

        def query_count(self, layer) -> int:
            return 1 if layer == 0 else 0

        def query_layer(self, layer, **kwargs: object) -> dict:
            return {"features": [parent] if layer == 0 else []}

        def get_attachments(self, *args: object) -> list:
            raise AssertionError("Parent layer has no attachments capability")

    monkeypatch.setattr(sources, "survey_client", lambda c: Client())
    monkeypatch.setattr(sources, "boundary", lambda c: box(-72, 42, -70, 43))
    config = RefreshConfig(run_id="fixture", run_directory=tmp_path / "survey_run")
    result = sources.freeze_survey(config)
    assert result["parents"] == 1 and result["attachments"] == 0
    assert read_json(config.run_directory / "survey/parents.json")[0] == parent


def test_missing_type_and_all_attachments_survive() -> None:
    common = {
        "oid": "1",
        "latitude": 42.35,
        "longitude": -71.06,
        "mutcd_code_field": None,
    }
    rows = [
        {
            **common,
            "attachment_oid": str(i),
            "attachment_public_url": f"https://example.com/{i}.jpg",
        }
        for i in (1, 2)
    ]
    selected, excluded = normalize_cartegraph(rows, box(-72, 42, -70, 43))
    assert len(selected) == 1 and len(selected[0]["attachments"]) == 2
    assert not excluded


def test_boundary_points_and_inactive_records() -> None:
    selected, excluded = normalize_cartegraph(
        [
            {
                "oid": "1",
                "longitude": -72,
                "latitude": 42,
                "asset_status_field": "Active",
            },
            {
                "oid": "2",
                "longitude": -71,
                "latitude": 42.5,
                "asset_status_field": "Removed",
            },
            {"oid": "3", "longitude": "nan", "latitude": 42.5},
        ],
        box(-72, 42, -70, 43),
    )
    assert len(selected) == 1
    assert {e["reason"] for e in excluded} == {"inactive_asset", "invalid_coordinates"}


def test_old_source_cannot_be_substituted() -> None:
    with pytest.raises(ValueError, match="stale"):
        require_fresh((datetime.now(UTC) - timedelta(days=30)).isoformat(), 192)
