"""A shared route ID must not join curbs belonging to different streets."""

import geopandas as gpd
import pytest
from blockface_creator.curb_generation import merge_adjacent_lines
from shapely.geometry import LineString


@pytest.mark.parametrize("same_street", [False, True])
def test_route_continuation_respects_street_boundary(same_street: bool) -> None:
    frame = gpd.GeoDataFrame(
        {
            "curb_id": [1, 2],
            "route_id": ["N112 NB"] * 2,
            "side": ["right"] * 2,
            "street_name": [
                "WASHINGTON STREET",
                "WASHINGTON STREET" if same_street else "DUDLEY STREET",
            ],
            "geometry": [
                LineString([(777000, 2950000), (777100, 2950000)]),
                LineString([(777100, 2950000), (777100, 2950100)]),
            ],
        },
        crs=2249,
    )
    result = merge_adjacent_lines(frame, "curb_id", "EPSG:2249", ["route_id", "side"])
    assert len(result) == (1 if same_street else 2)
    assert result.to_crs(2249).length.sum() == pytest.approx(200, abs=1e-5)
