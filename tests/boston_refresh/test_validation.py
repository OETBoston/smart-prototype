"""Coverage performance changes must retain the spatial publication gates."""

import geopandas as gpd
import pytest
from shapely.geometry import LineString, box, mapping
from shapely.geometry.base import BaseGeometry

from smart_prototype.boston_refresh.geometry import clip_path
from smart_prototype.boston_refresh.validation import CoverageError, coverage


def test_state_plane_roundoff_does_not_erase_buffer_strips() -> None:
    # These nearly collinear points reproduce a false 42-foot gap when buffering
    # directly in State Plane coordinates. The split at c must keep full coverage.
    a = (-71.115410223, 42.32306101)
    b = (-71.11542965649593, 42.323077614471316)
    c = (-71.11543005753678, 42.32307795713064)
    d = (-71.115533842, 42.323166633)
    faces = gpd.GeoDataFrame(
        {"blockface_id": ["face"], "geography": [LineString([a, d])]},
        geometry="geography",
        crs=4326,
    )
    segments = [
        {"blockface_id": "face", "segment_id": str(i), "geography": mapping(line)}
        for i, line in enumerate((LineString([a, b, c]), LineString([c, d])))
    ]
    result = coverage(faces, segments, box(*faces.total_bounds).buffer(0.001))
    assert result["segments"] == 2
    assert result["gaps_and_overlaps_verified"]


def fixture(lines: list[LineString]) -> tuple:
    projected = gpd.GeoDataFrame(
        {"blockface_id": [str(i) for i in range(len(lines))], "geography": lines},
        geometry="geography",
        crs=2249,
    )
    faces = projected.to_crs(4326)
    polygon = box(*faces.total_bounds).buffer(0.001)
    segments = [
        {
            "segment_id": f"segment-{row.blockface_id}",
            "blockface_id": row.blockface_id,
            "geography": mapping(row.geography),
        }
        for row in faces.itertuples()
    ]
    return faces, segments, polygon


def test_curved_faces_transform_once_and_buffer_boundary_once(monkeypatch) -> None:
    lines = [
        LineString(
            [
                (777000, 2950000 + i * 100),
                (777040, 2950000 + i * 100),
                (777080, 2950020 + i * 100),
            ]
        )
        for i in range(5)
    ]
    faces, segments, polygon = fixture(lines)
    original_buffer = BaseGeometry.buffer
    boundary_calls = []

    def count_buffer(self, distance, *args: object, **kwargs: object) -> object:
        if self is polygon:
            boundary_calls.append(distance)
        return original_buffer(self, distance, *args, **kwargs)

    monkeypatch.setattr(BaseGeometry, "buffer", count_buffer)
    result = coverage(faces, segments, polygon)
    assert boundary_calls == [1e-10]
    assert result["blockfaces"] == 5
    assert result["coverage_ft"] == pytest.approx(
        sum(line.length for line in lines), abs=1e-5
    )
    assert result["gaps_and_overlaps_verified"]


def test_missing_and_unexpected_faces_have_complete_diagnostics() -> None:
    faces, segments, polygon = fixture(
        [LineString([(777000, 2950000), (777100, 2950000)])]
    )
    segments[0]["blockface_id"] = "unexpected"
    with pytest.raises(CoverageError, match="1 missing, 1 unexpected") as error:
        coverage(faces, segments, polygon)
    assert error.value.diagnostics == {
        "missing_blockfaces": ["0"],
        "unexpected_blockfaces": ["unexpected"],
    }


@pytest.mark.parametrize("problem", ["gap", "overlap", "extra", "duplicate", "outside"])
def test_invalid_coverage_still_blocks(problem: str) -> None:
    face = LineString([(777000, 2950000), (777100, 2950000)])
    faces, segments, polygon = fixture([face])
    if problem == "gap":
        _, segments, _ = fixture([LineString([(777000, 2950000), (777090, 2950000)])])
    elif problem == "extra":
        _, segments, _ = fixture([LineString([(777000, 2950000), (777110, 2950000)])])
    elif problem in {"overlap", "duplicate"}:
        segments.append(
            {
                **segments[0],
                "segment_id": "other"
                if problem == "overlap"
                else segments[0]["segment_id"],
            }
        )
    else:
        polygon = box(-72, 40, -71.9, 40.1)
    with pytest.raises(ValueError):
        coverage(faces, segments, polygon)


def test_boundary_clipping_retains_multiple_pieces() -> None:
    faces, _, _ = fixture([LineString([(777000, 2950000), (777100, 2950000)])])
    line = faces.geometry.iloc[0]
    left = line.interpolate(0.2, normalized=True)
    right = line.interpolate(0.8, normalized=True)
    polygon = left.buffer(0.00003).union(right.buffer(0.00003))
    parts = clip_path(line, polygon)
    assert len(parts) == 2
    segments = [
        {"segment_id": str(i), "blockface_id": "0", "geography": mapping(part)}
        for i, part in enumerate(parts)
    ]
    assert coverage(faces, segments, polygon)["segments"] == 2


def test_boundary_clipping_preserves_repeated_edges_in_travel_order() -> None:
    line = LineString([(0, 0), (60, 0), (40, 0), (100, 0)])
    (part,) = clip_path(line, box(25, -1, 75, 1))
    assert list(part.coords) == [(25, 0), (60, 0), (40, 0), (75, 0)]
