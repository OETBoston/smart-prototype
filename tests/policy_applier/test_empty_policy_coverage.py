"""Uninterpreted sign anchors must not remove otherwise valid curb segments."""

import json

import geopandas as gpd
import pandas as pd
import pytest
from policy_applier.core import process_segment_policies
from shapely.geometry import LineString, Point


@pytest.mark.parametrize("reader_state", ["missing", "null", "usable"])
@pytest.mark.parametrize("cut_enabled", [False, True])
def test_segment_coverage_with_uninterpreted_signs(
    reader_state: str, cut_enabled: bool
) -> None:
    segments = gpd.GeoDataFrame(
        [
            {
                "segment_id": "before",
                "blockface_id": "face",
                "segment_seq": 0,
                "is_left_side_oneway": False,
                "geography": LineString([(-71.06, 42.35), (-71.0601, 42.35)]),
                "upstream_loc_list": None,
                "downstream_loc_list": ["sign-location"],
            },
            {
                "segment_id": "after",
                "blockface_id": "face",
                "segment_seq": 1,
                "is_left_side_oneway": False,
                "geography": LineString([(-71.0601, 42.35), (-71.0602, 42.35)]),
                "upstream_loc_list": ["sign-location"],
                "downstream_loc_list": None,
            },
        ],
        geometry="geography",
        crs=4326,
    )
    signs = pd.DataFrame([{"sign_id": "sign", "sign_location_id": "sign-location"}])
    locations = gpd.GeoDataFrame(
        [{"asset_location_id": "sign-location", "location": Point(-71.0601, 42.35)}],
        geometry="location",
        crs=4326,
    )
    regulation = {"rules": [{"activity": "no parking"}], "priority": 3}
    policies = pd.DataFrame(
        []
        if reader_state == "missing"
        else [
            {
                "sign_policy_id": "policy",
                "sign_id": "sign",
                "policy_arrow": None,
                "policy_json": regulation if reader_state == "usable" else None,
            }
        ],
        columns=["sign_policy_id", "sign_id", "policy_json", "policy_arrow"],
    )
    meters = pd.DataFrame(
        columns=[
            "start_asset_location_id",
            "end_asset_location_id",
            "meter_policy_id",
            "policy_json",
        ]
    )
    features = pd.DataFrame(columns=["feature_location", "feature_type"])
    if cut_enabled:
        segments.attrs["curb_cut_segments"] = {"after"}
    before = segments.copy(deep=True)
    result = process_segment_policies(
        segments,
        signs,
        locations,
        policies,
        meters,
        features,
        default_parking_anytime=False,
    )
    assert result is not None
    assert result["segment_id"].tolist() == ["before", "after"]
    expected = [regulation] if reader_state == "usable" else []
    from curb_utils.curb_cuts import CURB_CUT_POLICY

    after = (
        expected + [CURB_CUT_POLICY]
        if cut_enabled and CURB_CUT_POLICY not in expected
        else expected
    )
    assert result["policy_list"].map(json.loads).tolist() == [expected, after]
    pd.testing.assert_frame_equal(segments, before)
