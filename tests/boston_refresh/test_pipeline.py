"""Exercise the real segmenter, applier, evidence compiler and review serializer."""

from pathlib import Path

import geopandas as gpd
import pytest
from shapely.geometry import LineString, box, mapping, shape
from test_evidence import complete_fields

from smart_prototype.boston_refresh.artifacts import read_json, seal, write_json
from smart_prototype.boston_refresh.config import RefreshConfig
from smart_prototype.boston_refresh.runner import identifier, prepare
from smart_prototype.boston_refresh.sources import initialize


@pytest.mark.parametrize("cuts", [True, False])
def test_inherited_tiny_blockface_exclusion_is_audited(
    tmp_path: Path, cuts: bool
) -> None:
    config = make_run(tmp_path / "tiny", cuts=cuts)
    folder = config.run_directory / "support"
    faces = read_json(folder / "curb_blockfaces.json")
    tiny = (
        gpd.GeoSeries([LineString([(777050, 2950100), (777052, 2950100)])], crs=2249)
        .to_crs(4326)
        .iloc[0]
    )
    faces.append(
        {**faces[0], "blockface_id": identifier("tiny"), "geography": mapping(tiny)}
    )
    write_json(folder / "curb_blockfaces.json", faces, immutable=False)
    (folder / "manifest.json").unlink()
    seal(folder, {})
    prepare(config)
    exceptions = read_json(config.run_directory / "prepared/blockface_exceptions.json")
    assert len(exceptions) == 1
    assert exceptions[0]["blockface_id"] == identifier("tiny")
    assert exceptions[0]["reason"] == "existing_asset_free_tiny_blockface"
    assert exceptions[0]["length_ft"] == pytest.approx(2, abs=1e-6)
    validation = read_json(config.run_directory / "prepared/geometry_validation.json")
    assert validation["blockfaces"] == 1
    assert validation["documented_blockface_exceptions"] == 1


@pytest.mark.parametrize("changed_inputs", [False, True])
def test_failed_gate_resumes_only_with_unchanged_inputs(
    tmp_path: Path, monkeypatch, changed_inputs: bool
) -> None:
    import curb_segmenter.core

    from smart_prototype.boston_refresh import validation

    config = make_run(tmp_path / "resume")
    real_coverage = validation.coverage
    calls = []

    def fail_gate(*args: object, **kwargs: object) -> dict:
        calls.append(True)
        if len(calls) == 1:
            return real_coverage(*args, **kwargs)
        raise validation.CoverageError("test gate", {"missing_blockfaces": ["test"]})

    monkeypatch.setattr(validation, "coverage", fail_gate)
    with pytest.raises(validation.CoverageError, match="test gate"):
        prepare(config)
    assert (config.run_directory / "preparation_checkpoint/manifest.json").exists()
    assert not (config.run_directory / "prepared/manifest.json").exists()
    progress = read_json(config.run_directory / "preparation_progress.json")
    assert progress["diagnostics"] == {"missing_blockfaces": ["test"]}

    if changed_inputs:
        write_json(config.run_directory / "sign_matches.json", {"new": "match"})
        with pytest.raises(
            ValueError, match="checkpoint inputs or producing code changed"
        ):
            prepare(config)
        return

    def fail_build(*args: object, **kwargs: object) -> None:
        pytest.fail("Segmentation must not rerun when the checkpoint is valid")

    monkeypatch.setattr(
        curb_segmenter.core, "run_curb_segmentation_pipeline", fail_build
    )
    monkeypatch.setattr(validation, "coverage", real_coverage)
    assert prepare(config)["segments"] > 0


@pytest.mark.parametrize("end", [False, True])
def test_hydrant_subfoot_remainder_keeps_complete_coverage(
    tmp_path: Path, end: bool, monkeypatch
) -> None:
    from curb_segmenter.config import CurbSegmenterConfig
    from shapely.geometry import Point

    from smart_prototype.boston_refresh.validation import CoverageError

    config = make_run(tmp_path / "subfoot", cuts=False)
    folder = config.run_directory / "support"
    faces = read_json(folder / "curb_blockfaces.json")
    line = gpd.GeoSeries([shape(faces[0]["geography"])], crs=4326).to_crs(2249).iloc[0]
    # The configured hydrant radius is ten feet, leaving a 0.2-foot remainder.
    location = line.interpolate(line.length - 10.2 if end else 10.2)
    assert isinstance(location, Point)
    locations = read_json(folder / "asset_locations.json")
    locations[0]["location"] = mapping(
        gpd.GeoSeries([location], crs=2249).to_crs(4326).iloc[0]
    )
    write_json(folder / "asset_locations.json", locations, immutable=False)
    (folder / "manifest.json").unlink()
    seal(folder, {})
    original = CurbSegmenterConfig.model_validate
    with monkeypatch.context() as legacy:
        legacy.setattr(
            CurbSegmenterConfig,
            "model_validate",
            lambda data: original({**data, "min_segment_len_ft": 0.5}),
        )
        with pytest.raises(CoverageError, match="Unexplained coverage"):
            prepare(config)
    prepare(config)
    report = read_json(config.run_directory / "prepared/geometry_validation.json")
    assert report["coverage_ft"] == pytest.approx(line.length, abs=1e-5)
    rows = read_json(config.run_directory / "prepared/segments.json")
    assert any(any(p["priority"] < 3 for p in r["policy_list"]) for r in rows)


def test_segmentation_gate_runs_before_policy_propagation(
    tmp_path: Path, monkeypatch
) -> None:
    import policy_applier.core

    from smart_prototype.boston_refresh import validation

    config = make_run(tmp_path / "early")

    def fail_gate(*args: object, **kwargs: object) -> None:
        raise ValueError("early geometry failure")

    def forbid_policies(*args: object, **kwargs: object) -> None:
        pytest.fail("Policies must not run on invalid geometry")

    monkeypatch.setattr(validation, "coverage", fail_gate)
    monkeypatch.setattr(
        policy_applier.core, "process_segment_policies", forbid_policies
    )
    with pytest.raises(ValueError, match="early geometry failure"):
        prepare(config)
    assert not (config.run_directory / "preparation_checkpoint/manifest.json").exists()


def make_run(
    directory: Path, *, cuts: bool = True, run_id: str = "fixture"
) -> RefreshConfig:
    config = RefreshConfig(
        run_id=run_id,
        run_directory=directory,
        curb_cuts_enabled=cuts,
        support={
            k: identifier(k)
            for k in ("blockface_creator", "fire_hydrant", "bus_stop", "parking_meters")
        },
    )
    initialize(config)
    line = LineString(
        [(777000, 2950000), (777040, 2950000), (777080, 2950020), (777120, 2950020)]
    )

    def wgs(geometry) -> object:
        return gpd.GeoSeries([geometry], crs=2249).to_crs(4326).iloc[0]

    geographic = wgs(line)
    polygon = box(*geographic.buffer(0.001).bounds)
    write_json(
        directory / "boundary.geojson",
        {
            "type": "FeatureCollection",
            "features": [{"type": "Feature", "geometry": mapping(polygon)}],
        },
    )
    source = identifier("support_source")
    hydrant = identifier("hydrant")
    frames = {
        "curb_blockfaces": [
            {
                "blockface_id": identifier("face"),
                "job_id": str(config.support.blockface_creator),
                "is_left_side_oneway": False,
                "geography": mapping(geographic),
            }
        ],
        "asset_locations": [
            {
                "asset_location_id": hydrant,
                "data_source_id": source,
                "job_id": str(config.support.fire_hydrant),
                "source_location_id": "hydrant",
                "location": mapping(wgs(line.interpolate(70))),
            }
        ],
        "nonsign_features": [
            {
                "feature_id": identifier("hydrant-feature"),
                "feature_location": hydrant,
                "feature_type": "fire_hydrant",
                "feature_description": None,
            }
        ],
        "meter_policies": [],
        "data_sources": [{"data_source_id": source, "source_name": "fixture"}],
        "asset_jobs": [
            {"job_id": str(getattr(config.support, k)), "job_name": k}
            for k in ("fire_hydrant", "bus_stop", "parking_meters")
        ],
        "blockface_jobs": [
            {"job_id": str(config.support.blockface_creator), "job_name": "fixture"}
        ],
    }
    for table, rows in frames.items():
        write_json(directory / "support" / f"{table}.json", rows)
    seal(directory / "support", {})
    point = wgs(line.interpolate(30))
    observation = {
        "observation_id": "cartegraph:one",
        "source_id": "one",
        "source": "cartegraph",
        "location_identity": "cartegraph:one",
        "latitude": point.y,
        "longitude": point.x,
    }
    cut = wgs(line.interpolate(70))
    for source_name, observations in (("cartegraph", [observation]), ("survey", [])):
        write_json(directory / source_name / "observations.json", observations)
        write_json(
            directory / source_name / "attachments.json",
            [
                {
                    "observation_id": "cartegraph:one",
                    "attachment_id": "photo",
                    "sha256": "fixture",
                    "path": "fixture.jpg",
                    "status": "downloaded",
                }
            ]
            if source_name == "cartegraph"
            else [],
        )
        if source_name == "survey":
            write_json(
                directory / source_name / "parents.json",
                [
                    {
                        "attributes": {
                            "globalid": identifier("cut"),
                            "curb_cut": "yes",
                            "curb_cut_length": 2,
                        },
                        "geometry": {"x": cut.x, "y": cut.y},
                    }
                ],
            )
        seal(directory / source_name, {})
    reading = {
        "reading_id": identifier("reading"),
        "attachment_id": "photo",
        "observation_id": "cartegraph:one",
        "source": "cartegraph",
        "sha256": "fixture",
        "folder": "cartegraph",
        "path": "fixture.jpg",
        "screening": {"result": {"sign_present": "yes", "relevant": "yes"}},
        "reading": {
            "result": {
                "signs": [
                    {
                        "face_label": "one",
                        "role": "main",
                        "source_location": "same_pole",
                        "whole_face_visible": True,
                        "transcription": "Loading Monday 9-17",
                        "regulations": [
                            {"label": "one", "fields": complete_fields(arrow="both")}
                        ],
                    }
                ]
            }
        },
    }
    write_json(directory / "readings/fixture/records/one.json", reading)
    seal(directory / "readings/fixture", {"complete": True})
    write_json(directory / "selected_reading.json", {"contract_id": "fixture"})
    return config


def test_prepare_preserves_short_cut_and_hydrant(tmp_path: Path) -> None:
    config = make_run(tmp_path / "with_cut")
    result = prepare(config)
    rows = read_json(config.run_directory / "prepared/segments.json")
    assert result["ready"] == 1
    cut_rows = [r for r in rows if r["curb_cut_feature_ids"]]
    assert cut_rows
    length = (
        gpd.GeoSeries([shape(r["geography"]) for r in cut_rows], crs=4326)
        .to_crs(2249)
        .length.sum()
    )
    assert length == pytest.approx(2, abs=0.02)
    for row in cut_rows:
        assert any(p["priority"] == 3 for p in row["policy_list"])
        assert any(p["priority"] < 3 for p in row["policy_list"])
    baseline = make_run(tmp_path / "without_cut", cuts=False)
    prepare(baseline)
    baseline_rows = read_json(baseline.run_directory / "prepared/segments.json")
    with_length = (
        gpd.GeoSeries([shape(r["geography"]) for r in rows], crs=4326)
        .to_crs(2249)
        .length.sum()
    )
    base_length = (
        gpd.GeoSeries([shape(r["geography"]) for r in baseline_rows], crs=4326)
        .to_crs(2249)
        .length.sum()
    )
    assert with_length == pytest.approx(base_length, abs=0.001)
    assert not any(r["curb_cut_feature_ids"] for r in baseline_rows)


def test_preparation_and_api_ids_repeat_with_same_evidence(tmp_path: Path) -> None:
    from smart_prototype.boston_refresh.review import api_rows

    results = []
    for name in ("first", "second"):
        config = make_run(tmp_path / name)
        prepare(config)
        rows = read_json(config.run_directory / "prepared/segments.json")
        results.append(api_rows(rows, "2026-10-21T00:00:00+00:00"))
    for table in results[0]:
        assert results[0][table] == results[1][table]


def test_review_export_retains_coordinates_and_street_view(tmp_path: Path) -> None:
    import csv

    from openpyxl import load_workbook

    from smart_prototype.boston_refresh.review import export_review

    config = make_run(tmp_path / "export")
    prepare(config)
    report = export_review(config)
    assert report["candidate_counts"] == {"ready": 1}
    workbook = load_workbook(config.run_directory / "review/sign_review.xlsx")
    assert workbook.sheetnames == [
        "Sign review",
        "Policy conflicts",
        "Source exceptions",
    ]
    sheet = workbook["Sign review"]
    names = [cell.value for cell in sheet[1]]
    with (config.run_directory / "review/sign_review.csv").open(
        encoding="utf-8-sig", newline=""
    ) as handle:
        rows = list(csv.DictReader(handle))
    assert sheet.max_row == len(rows) + 1
    for i, row in enumerate(rows, 2):
        latitude = sheet.cell(i, names.index("latitude") + 1)
        link = sheet.cell(i, names.index("street_view") + 1)
        assert isinstance(latitude.value, float)
        assert float(row["latitude"]) == pytest.approx(latitude.value)
        assert link.hyperlink.target == row["street_view"]
        assert all(cell.data_type != "f" for cell in sheet[i])
    workbook.close()
    assert export_review(config) == report


def test_streamed_review_preserves_literal_text_and_large_csv_reference(
    tmp_path: Path,
) -> None:
    from openpyxl import Workbook, load_workbook

    from smart_prototype.boston_refresh.review import append_review_sheet

    workbook = Workbook(write_only=True)
    append_review_sheet(
        workbook,
        "Evidence",
        ["text", "latitude"],
        [{"text": "=1+1", "latitude": 42.3}, {"text": "x" * 40000, "latitude": 42.4}],
    )
    path = tmp_path / "evidence.xlsx"
    workbook.save(path)
    saved = load_workbook(path)
    assert saved.active["A2"].data_type == "s"
    assert saved.active["A2"].value == "=1+1"
    assert saved.active["A3"].value.endswith("[continued in the matching CSV]")
    assert saved.active["B3"].value == 42.4
    saved.close()
