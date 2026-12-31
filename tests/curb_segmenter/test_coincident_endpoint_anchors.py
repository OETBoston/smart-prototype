"""Coincident endpoint signs survive boundary filling and tiny-segment merging."""

from math import isnan
from uuid import UUID

import geopandas as gpd
import pytest
from curb_segmenter.curb_segmentation import (
    create_curb_segments_table,
    create_curb_segments_with_parking_asset,
    merge_tiny_curb_segments,
    snap_points_to_curbs,
)
from shapely.geometry import LineString, Point

X, Y = 777000, 2950000
FACE = "11111111-1111-1111-1111-111111111111"
A, B, C, HYDRANT = [str(UUID(int=value)) for value in range(1, 5)]


def anchor_ids(value: object) -> set[str]:
    if value is None or (isinstance(value, float) and isnan(value)):
        return set()
    if isinstance(value, str):
        return set(value.strip("{}").split(",")) if value else set()
    return {str(item) for item in value}


@pytest.mark.parametrize("endpoint", [0, 100])
@pytest.mark.parametrize("reverse_input", [False, True])
def test_two_endpoint_signs_survive_without_moving_hydrant_boundary(
    endpoint: int, reverse_input: bool
) -> None:
    curbs = gpd.GeoDataFrame(
        [
            {
                "blockface_id": FACE + f":BS1:FS{i}",
                "is_left_side_oneway": False,
                "segment_length_ft": end - start,
                "bs_id": None,
                "fh_id": HYDRANT if i == 2 else None,
                "geometry": LineString([(X + start, Y), (X + end, Y)]),
            }
            for i, (start, end) in enumerate([(0, 40), (40, 60), (60, 100)], 1)
        ],
        geometry="geometry",
        crs=2249,
    )
    endpoint_x = X - 2 if endpoint == 0 else X + 102
    specs = [
        (A, Point(endpoint_x, Y + 1)),
        (B, Point(endpoint_x, Y + 2)),
        (C, Point(X + 80, Y + 1)),
    ]
    if reverse_input:
        specs.reverse()
    signs = gpd.GeoDataFrame(
        [{"ps_id": identity, "geometry": point} for identity, point in specs],
        geometry="geometry",
        crs=2249,
    )
    snapped, unsnapped = snap_points_to_curbs(
        signs, "ps_id", curbs, "blockface_id", snap_tolerance_ft=30
    )
    assert unsnapped.empty
    segments = create_curb_segments_with_parking_asset(
        curbs.copy(), "blockface_id", snapped, "ps_id", "PS", ["bs_id", "fh_id"]
    )
    segments["blockface_id"] += ":PM1"
    segments["start_mp_id"] = None
    segments["end_mp_id"] = None
    before_merge, _, _ = create_curb_segments_table(
        segments, output_crs=4326, test=True
    )
    assets = {
        "parking_sign": signs,
        "fire_hydrant": gpd.GeoDataFrame(
            [{"fh_id": HYDRANT, "geometry": Point(X + 50, Y)}],
            geometry="geometry",
            crs=2249,
        ),
        "bus_stop": gpd.GeoDataFrame(
            columns=["bs_id", "geometry"], geometry="geometry", crs=2249
        ),
        "parking_meters": gpd.GeoDataFrame(
            columns=["mp_id", "geometry"], geometry="geometry", crs=2249
        ),
    }
    merged = merge_tiny_curb_segments(
        before_merge, length_threshold=3, asset_dict=assets
    ).to_crs(2249)
    anchors = set()
    for column in ("upstream_loc_list", "downstream_loc_list"):
        for value in merged[column]:
            anchors.update(anchor_ids(value))
    assert {A, B, C, HYDRANT} <= anchors
    assert len(merged) == 4
    assert merged.geometry.length.sum() == pytest.approx(100, abs=1e-6)
    assert merged.geometry.length.tolist() == pytest.approx([40, 20, 20, 20], abs=1e-6)
    hydrant = merged.iloc[1]
    assert anchor_ids(hydrant.upstream_loc_list) == {HYDRANT}
    assert anchor_ids(hydrant.downstream_loc_list) == {HYDRANT}
    assert list(hydrant.geography.coords)[0] == pytest.approx((X + 40, Y), abs=1e-6)
    assert list(hydrant.geography.coords)[-1] == pytest.approx((X + 60, Y), abs=1e-6)
    endpoint_row = merged.iloc[0 if endpoint == 0 else -1]
    endpoint_column = "upstream_loc_list" if endpoint == 0 else "downstream_loc_list"
    assert {A, B} <= anchor_ids(endpoint_row[endpoint_column])
