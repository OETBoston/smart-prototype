"""Survey reconciliation and physically measured curb-cut overlay regressions."""

from copy import deepcopy
from uuid import UUID

import geopandas as gpd
import pandas as pd
import pytest
from curb_utils.curb_cuts import (
    CURB_CUT_POLICY,
    blockface_segment_measures,
    normalize_survey_cuts,
    overlay_curb_cuts,
)
from geopandas.testing import assert_geodataframe_equal
from shapely.geometry import LineString, Point
from shapely.ops import substring

SOURCE = "https://example.test/FeatureServer"
GID_A = "11111111-1111-1111-1111-111111111111"
GID_B = "22222222-2222-2222-2222-222222222222"


def parent(gid: str = GID_A, width: object = 12, **attrs: object) -> dict:
    return {
        "attributes": {
            "GlobalID": gid,
            "curb_cut": "yes",
            "curb_cut_length": width,
            **attrs,
        },
        "geometry": {"x": -71.06, "y": 42.35, "spatialReference": {"wkid": 4326}},
    }


def geometry_inputs(
    cut_specs: list[tuple],
    line: LineString | None = None,
    spans: list[tuple] | None = None,
) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame, gpd.GeoDataFrame]:
    line = line if line is not None else LineString([(0, 0), (100, 0)])
    spans = spans if spans is not None else [(0, line.length)]
    faces = gpd.GeoDataFrame(
        [{"blockface_id": "face", "geography": line}], geometry="geography", crs=2249
    )
    segments = gpd.GeoDataFrame(
        [
            {
                "segment_id": f"segment-{i}",
                "blockface_id": "face",
                "segment_seq": i,
                "geography": substring(line, start, end),
                "upstream_location": f"up-{i}",
                "downstream_location": f"down-{i}",
                "upstream_loc_list": [f"up-{i}"],
                "downstream_loc_list": [f"down-{i}"],
                "upstream_asset": "FH",
                "downstream_asset": "BS",
                "seg_length": end - start,
            }
            for i, (start, end) in enumerate(spans)
        ],
        geometry="geography",
        crs=2249,
    )
    cuts = gpd.GeoDataFrame(
        [
            {"feature_id": feature_id, "geometry": point, "width_ft": width}
            for feature_id, point, width in cut_specs
        ],
        columns=["feature_id", "geometry", "width_ft"],
        geometry="geometry",
        crs=2249,
    )
    return segments, faces, cuts


def test_parent_cut_imports_without_repeats_and_preserves_raw_source() -> None:
    raw = parent("{" + GID_A.upper() + "}", " 12.5 ", sign_type="other")
    frozen = deepcopy(raw)
    records, exceptions = normalize_survey_cuts([raw], SOURCE)
    assert not exceptions
    assert raw == frozen
    record = records[0]
    assert record["source_location_id"] == GID_A
    assert record["width_ft"] == 12.5
    assert record["longitude"] == -71.06
    assert record["latitude"] == 42.35
    assert record["feature_type"] == "curb_cut"
    assert record["source_attributes"]["curb_cut_length"] == " 12.5 "
    assert record["source_geometry"] == raw["geometry"]
    assert len({UUID(record[k]) for k in ("feature_id", "asset_location_id")}) == 2
    assert record["asset_location_id"] != GID_A


def test_identity_is_stable_across_width_updates_and_service_layer_url() -> None:
    initial, _ = normalize_survey_cuts([parent(width=12)], SOURCE)
    updated, _ = normalize_survey_cuts([parent(width=20)], SOURCE + "/0/")
    assert initial[0]["feature_id"] == updated[0]["feature_id"]
    other, _ = normalize_survey_cuts([parent()], SOURCE, layer_id=1)
    assert initial[0]["feature_id"] != other[0]["feature_id"]


@pytest.mark.parametrize("value", [None, "", 0, -1, "bad", "inf", "nan", True])
def test_invalid_widths_are_explicit_exceptions(value: object) -> None:
    records, exceptions = normalize_survey_cuts([parent(width=value)], SOURCE)
    assert records == []
    assert exceptions[0]["reason"] == ["invalid_width"]


@pytest.mark.parametrize(
    "geometry",
    [
        None,
        {"x": 181, "y": 42},
        {"x": -71, "y": "NaN"},
        {"x": 1, "y": 2, "spatialReference": {"wkid": 2249}},
    ],
)
def test_invalid_or_projected_source_points_are_rejected(geometry: dict) -> None:
    raw = parent()
    raw["geometry"] = geometry
    records, exceptions = normalize_survey_cuts([raw], SOURCE)
    assert records == []
    assert exceptions[0]["reason"] == ["invalid_point"]


def test_non_cuts_are_ignored_and_missing_ids_reconciled() -> None:
    records, exceptions = normalize_survey_cuts(
        [parent(curb_cut="no"), parent(gid="bad")], SOURCE
    )
    assert not records
    assert exceptions[0]["reason"] == ["invalid_globalid"]
    assert len(exceptions) == 1


def test_duplicate_observations_choose_stable_parent_and_report_duplicates() -> None:
    records, exceptions = normalize_survey_cuts(
        [parent(GID_B), parent(GID_A), parent(GID_A)], SOURCE
    )
    assert len(records) == 1
    assert records[0]["source_location_id"] == GID_A
    assert len(exceptions) == 2
    assert {row["reason"][0] for row in exceptions} == {
        "duplicate_record",
        "duplicate_observation",
    }
    assert {row["duplicate_of"] for row in exceptions} == {GID_A}


def test_conflicting_globalid_does_not_choose_arbitrary_width() -> None:
    records, exceptions = normalize_survey_cuts(
        [parent(width=10), parent(width=20)], SOURCE
    )
    assert not records
    assert len(exceptions) == 2
    assert all(row["reason"] == ["conflicting_globalid"] for row in exceptions)


def test_no_cuts_preserves_full_original_schema_ids_and_input() -> None:
    segments, faces, cuts = geometry_inputs([])
    before = segments.copy(deep=True)
    result, memberships, audit = overlay_curb_cuts(segments, faces, cuts)
    assert_geodataframe_equal(result, before)
    assert_geodataframe_equal(segments, before)
    assert memberships.empty and audit == []


def test_midpoint_width_anchor_preservation_and_no_input_mutation() -> None:
    segments, faces, cuts = geometry_inputs([("cut", Point(50, 8), 20)])
    before = segments.copy(deep=True)
    result, memberships, audit = overlay_curb_cuts(segments, faces, cuts)
    assert result.geometry.length.tolist() == pytest.approx([40, 20, 40])
    assert result["segment_seq"].tolist() == [0, 1, 2]
    assert result["source_segment_id"].tolist() == ["segment-0"] * 3
    assert result["curb_cut_feature_ids"].tolist() == [(), ("cut",), ()]
    assert len(memberships) == 1
    assert memberships.iloc[0]["segment_id"] == result.iloc[1]["segment_id"]
    assert result.iloc[0]["upstream_location"] == "up-0"
    assert result.iloc[2]["downstream_location"] == "down-0"
    assert pd.isna(result.iloc[1]["upstream_location"])
    assert pd.isna(result.iloc[1]["downstream_location"])
    assert result.iloc[0]["downstream_loc_list"] is None
    assert result.iloc[2]["upstream_loc_list"] is None
    assert audit[0]["status"] == "accepted"
    assert audit[0]["snap_distance_ft"] == 8
    assert_geodataframe_equal(segments, before)
    second, second_memberships, _ = overlay_curb_cuts(segments, faces, cuts)
    assert_geodataframe_equal(result, second)
    pd.testing.assert_frame_equal(memberships, second_memberships)


def test_curved_blockface_measures_along_curve_not_chord() -> None:
    line = LineString([(0, 0), (50, 0), (50, 50)])
    inputs = geometry_inputs([("cut", Point(50, 0), 20)], line)
    result, _, _ = overlay_curb_cuts(*inputs)
    cut = result.loc[result["curb_cut_feature_ids"] == ("cut",)].iloc[0].geography
    assert list(cut.coords) == [(40, 0), (50, 0), (50, 10)]
    assert cut.length == 20


def test_endpoint_clipping_does_not_extend_onto_another_blockface() -> None:
    inputs = geometry_inputs([("cut", Point(2, 0), 10)])
    result, _, audit = overlay_curb_cuts(*inputs)
    assert result.geometry.length.tolist() == pytest.approx([7, 93])
    assert audit[0]["status"] == "clipped"
    assert audit[0]["start_ft"] == 0
    assert audit[0]["end_ft"] == 7
    assert audit[0]["covered_width_ft"] == 7


def test_short_cut_survives_without_tiny_segment_merging() -> None:
    result, memberships, _ = overlay_curb_cuts(
        *geometry_inputs([("cut", Point(50, 0), 0.5)])
    )
    assert result.geometry.length.tolist() == pytest.approx([49.75, 0.5, 49.75])
    assert len(memberships) == 1


def test_overlapping_cuts_retain_all_memberships() -> None:
    inputs = geometry_inputs([("a", Point(50, 0), 20), ("b", Point(55, 0), 20)])
    result, memberships, _ = overlay_curb_cuts(*inputs)
    assert result.geometry.length.tolist() == pytest.approx([40, 5, 15, 5, 35])
    assert result["curb_cut_feature_ids"].tolist() == [
        (),
        ("a",),
        ("a", "b"),
        ("b",),
        (),
    ]
    assert memberships.groupby("feature_id").size().to_dict() == {"a": 2, "b": 2}
    permuted, _, _ = overlay_curb_cuts(inputs[0], inputs[1], inputs[2].iloc[::-1])
    assert_geodataframe_equal(result, permuted)


def test_existing_asset_boundary_is_preserved_inside_cut() -> None:
    inputs = geometry_inputs([("cut", Point(50, 0), 20)], spans=[(0, 50), (50, 100)])
    result, memberships, _ = overlay_curb_cuts(*inputs)
    assert result.geometry.length.tolist() == pytest.approx([40, 10, 10, 40])
    assert result.iloc[1]["downstream_location"] == "down-0"
    assert result.iloc[2]["upstream_location"] == "up-1"
    assert result.iloc[1]["downstream_asset"] == "BS"
    assert result.iloc[2]["upstream_asset"] == "FH"
    assert len(memberships) == 2


def test_equally_near_blockfaces_are_rejected_with_candidates() -> None:
    segments, faces, cuts = geometry_inputs([("cut", Point(50, 5), 10)])
    faces.loc[len(faces)] = ["other", LineString([(0, 10), (100, 10)])]
    faces = faces.set_geometry("geography", crs=2249)
    result, memberships, audit = overlay_curb_cuts(segments, faces, cuts)
    assert_geodataframe_equal(result, segments)
    assert memberships.empty
    assert audit[0]["reason"] == "ambiguous_blockface"
    assert audit[0]["candidates"] == ["face", "other"]


@pytest.mark.parametrize("distance,accepted", [(30, True), (30.01, False)])
def test_maximum_snap_distance_in_feet(distance: float, accepted: bool) -> None:
    _, memberships, audit = overlay_curb_cuts(
        *geometry_inputs([("cut", Point(50, distance), 10)])
    )
    assert (not memberships.empty) == accepted
    assert audit[0]["status"] == ("accepted" if accepted else "rejected")
    if not accepted:
        assert audit[0]["reason"] == "unsnapped"


def test_missing_baseline_coverage_is_explicit_and_not_partially_restricted() -> None:
    segments, faces, cuts = geometry_inputs(
        [("cut", Point(50, 0), 30)], spans=[(0, 40), (60, 100)]
    )
    result, memberships, audit = overlay_curb_cuts(segments, faces, cuts)
    assert_geodataframe_equal(result, segments)
    assert memberships.empty
    assert audit[0]["reason"] == "incomplete_segment_coverage"
    assert audit[0]["covered_width_ft"] == 10


def test_reversed_segment_preserves_direction_and_anchors() -> None:
    segments, faces, cuts = geometry_inputs([("cut", Point(20, 0), 10)])
    segments.loc[0, "geography"] = LineString([(100, 0), (0, 0)])
    result, _, _ = overlay_curb_cuts(segments, faces, cuts)
    assert result.geometry.length.tolist() == pytest.approx([75, 10, 15])
    assert list(result.iloc[0].geography.coords)[0] == (100, 0)
    assert result.iloc[0]["upstream_location"] == "up-0"
    assert result.iloc[-1]["downstream_location"] == "down-0"


def test_measures_in_feet_with_geographic_inputs_and_preserves_output_crs() -> None:
    line = LineString([(775000, 2952000), (775100, 2952000)])
    segments, faces, cuts = geometry_inputs([("cut", Point(775050, 2952003), 20)], line)
    result, memberships, audit = overlay_curb_cuts(
        segments.to_crs(4326), faces.to_crs(4326), cuts.to_crs(4326)
    )
    assert result.crs.to_epsg() == 4326
    assert result.geometry.name == "geography"
    assert result.to_crs(2249).geometry.length.tolist() == pytest.approx([40, 20, 40])
    assert audit[0]["snap_distance_ft"] == pytest.approx(3)
    assert len(memberships) == 1


def test_inconsistent_baseline_geometry_fails_closed() -> None:
    segments, faces, cuts = geometry_inputs([("cut", Point(50, 0), 20)])
    segments.loc[0, "geography"] = LineString([(0, 0), (50, 15), (100, 0)])
    with pytest.raises(ValueError, match="original blockface"):
        overlay_curb_cuts(segments, faces, cuts)


def test_policy_is_all_time_no_parking_with_no_purpose_selector() -> None:
    assert CURB_CUT_POLICY == {"rules": [{"activity": "no parking"}], "priority": 3}


def test_nonsimple_original_path_keeps_short_reversal_within_cut() -> None:
    line = LineString([(0, 0), (50, 0), (49.998, 0), (100, 0)])
    assert not line.is_simple
    data = geometry_inputs([("cut", Point(60, 1), 40)], line=line)
    result, memberships, audit = overlay_curb_cuts(*data)
    assert audit[0]["status"] == "accepted"
    assert len(memberships) == 1
    assert result.geometry.length.tolist() == pytest.approx([40.004, 40, 20])
    covered = result.loc[result.curb_cut_feature_ids == ("cut",)].iloc[0]
    assert list(covered.geography.coords)[1:3] == [(50, 0), (49.998, 0)]
    assert result.geometry.length.sum() == pytest.approx(line.length)
    assert pd.isna(covered.upstream_location)
    assert pd.isna(covered.downstream_location)


def test_unrelated_nonsimple_face_does_not_reject_valid_cut() -> None:
    segments, faces, cuts = geometry_inputs([("cut", Point(50, 1), 10)])
    other = LineString([(0, 100), (50, 100), (49.998, 100), (100, 100)])
    faces = gpd.GeoDataFrame(
        [*faces.to_dict("records"), {"blockface_id": "other", "geography": other}],
        geometry="geography",
        crs=2249,
    )
    result, memberships, audit = overlay_curb_cuts(segments, faces, cuts)
    assert audit[0]["status"] == "accepted"
    assert len(result) == 3
    assert len(memberships) == 1


def test_cut_at_two_positions_on_same_face_is_explicitly_ambiguous() -> None:
    line = LineString([(0, 0), (10, 10), (0, 10), (10, 0), (20, 0)])
    data = geometry_inputs([("cut", Point(5, 5), 4)], line=line)
    result, memberships, audit = overlay_curb_cuts(*data)
    assert_geodataframe_equal(result, data[0])
    assert memberships.empty
    assert audit[0]["reason"] == "ambiguous_blockface_position"
    assert len(audit[0]["candidate_measures_ft"]) == 2


def test_repeated_segment_path_requires_an_unambiguous_interval() -> None:
    face = LineString([(0, 0), (10, 0), (0, 0), (10, 0), (20, 0)])
    with pytest.raises(ValueError, match="ambiguous positions"):
        blockface_segment_measures(LineString([(0, 0), (10, 0)]), face)
