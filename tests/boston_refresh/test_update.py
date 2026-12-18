import io
from copy import deepcopy
from pathlib import Path

import pytest
from PIL import Image
from test_evidence import complete_fields, observation

from smart_prototype.boston_refresh.normalization import normalize_fields
from smart_prototype.boston_refresh.reconcile import compile_policy, merge_fields
from smart_prototype.boston_refresh.recovery import primary_jpeg


def normalized_policy(fields: list[dict], text: str = "") -> tuple:
    normalized, audit = normalize_fields(fields, text)
    merged, _ = merge_fields([observation(normalized)])
    return *compile_policy(merged), audit


def test_supported_period_and_purpose_keep_the_condition_and_original() -> None:
    fields = complete_fields(
        designated_period="during snow emergency", purposes="emergency_use"
    )
    original = deepcopy(fields)
    policy, issues, audit = normalized_policy(fields)
    assert not issues
    assert policy["time_spans"][0]["designated_period"] == ["snow emergency"]
    assert policy["rules"][0]["purposes"] == ["emergency_use"]
    assert len(audit) == 2 and fields == original


def test_calendar_period_is_moved_without_broadening() -> None:
    policy, issues, audit = normalized_policy(
        complete_fields(calendar_other="DURING SNOW EMERGENCY")
    )
    assert not issues and audit
    assert policy["time_spans"][0]["designated_period"] == ["snow emergency"]


@pytest.mark.parametrize(
    "clause",
    [
        "EXCEPT HOLIDAYS",
        "During school days except holidays",
        "6 hours before Red Sox games",
        "April 2 to November 29",
    ],
)
def test_unknown_calendar_clauses_remain_blocked(clause: str) -> None:
    policy, issues, _ = normalized_policy(complete_fields(calendar_other=clause))
    assert policy is None and issues == ["unsupported_calendar"]


def test_conflicting_periods_and_missing_hours_are_not_invented() -> None:
    fields = complete_fields(
        calendar_other="snow emergency", designated_period=["school days"]
    )
    assert normalized_policy(fields)[0] is None
    fields = complete_fields(calendar_other="snow emergency")
    next(f for f in fields if f["name"] == "time_of_day_end").update(
        status="unreadable", value_json="null", visible_text=""
    )
    assert "unknown:time_of_day_end" in normalized_policy(fields)[1]


def test_description_removed_only_when_exact_and_corroborated() -> None:
    fields = complete_fields(
        designated_period="street cleaning", calendar_other="STREET CLEANING"
    )
    assert normalized_policy(fields)[0] is None
    assert normalized_policy(fields, "STREET CLEANING MONDAY 9-17")[0] is not None
    fields = complete_fields(calendar_other="Street cleaning except holidays")
    assert normalized_policy(fields, "Street cleaning except holidays")[0] is None


def test_visible_exception_cannot_be_reinterpreted_as_a_positive_period() -> None:
    fields = complete_fields(calendar_other="holidays")
    next(f for f in fields if f["name"] == "calendar_other")["visible_text"] = (
        "EXCEPT HOLIDAYS"
    )
    assert normalized_policy(fields)[1] == ["unsupported_calendar"]


def test_mpo_primary_picture_derivative_is_readable_and_deterministic() -> None:
    buffer = io.BytesIO()
    first = Image.new("RGB", (30, 20), "red")
    second = Image.new("RGB", (30, 20), "blue")
    first.save(buffer, format="MPO", save_all=True, append_images=[second])
    original = buffer.getvalue()
    jpeg, metadata = primary_jpeg(original)
    assert metadata["source_frames"] == 2 and metadata["selected_frame"] == 0
    with Image.open(io.BytesIO(jpeg)) as image:
        assert image.format == "JPEG" and image.size == (30, 20)
        red, _, blue = image.getpixel((15, 10))
        assert red > 240 and blue < 10
    assert primary_jpeg(original)[0] == jpeg
    assert primary_jpeg(b"not a picture") is None


def test_supplement_preserves_frozen_originals_and_reconciles_exclusions(
    tmp_path: Path,
) -> None:
    from smart_prototype.boston_refresh.artifacts import (
        digest,
        read_json,
        seal,
        write_json,
    )
    from smart_prototype.boston_refresh.config import RefreshConfig
    from smart_prototype.boston_refresh.recovery import recover_images, recovered_inputs
    from smart_prototype.boston_refresh.sources import UnsupportedImage, save_photo

    config = RefreshConfig(
        run_id="recovery", run_directory=tmp_path, recover_images=True
    )
    buffer = io.BytesIO()
    Image.new("RGB", (20, 20), "red").save(
        buffer,
        format="MPO",
        save_all=True,
        append_images=[Image.new("RGB", (20, 20), "blue")],
    )
    with pytest.raises(UnsupportedImage) as error:
        save_photo(tmp_path / "cartegraph", buffer.getvalue())
    rows = [
        {
            **error.value.original,
            "observation_id": "one",
            "attachment_id": "1",
            "uri": "https://example.test/photo.jpeg",
            "status": "unsupported_image",
        }
    ]
    for source, records in (("cartegraph", rows), ("survey", [])):
        write_json(tmp_path / source / "attachments.json", records)
        seal(tmp_path / source, {})
    before = digest(tmp_path / "cartegraph/manifest.json")
    report = recover_images(config)
    assert report["recovered"] == 1 and report["excluded"] == 0
    derived = recovered_inputs(config)[0]
    assert derived["original_sha256"] == rows[0]["sha256"]
    assert derived["sha256"] != derived["original_sha256"]
    assert read_json(tmp_path / "cartegraph/attachments.json") == rows
    assert digest(tmp_path / "cartegraph/manifest.json") == before
    assert recover_images(config) == report


def test_quality_gate_rejects_omissions_and_stale_conversion(tmp_path: Path) -> None:
    from test_pipeline import make_run

    from smart_prototype.boston_refresh.artifacts import read_json
    from smart_prototype.boston_refresh.quality_gate import validate_candidates
    from smart_prototype.boston_refresh.runner import prepare

    config = make_run(tmp_path / "quality")
    prepare(config)
    readings = read_json(config.run_directory / "prepared/readings.json")
    candidates = read_json(config.run_directory / "prepared/candidates.json")
    assert validate_candidates(readings, candidates, {})["statuses"] == {"ready": 1}
    with pytest.raises(ValueError, match="identities"):
        validate_candidates(readings, [], {})
    candidates[0]["policy"]["rules"][0]["activity"] = "parking"
    with pytest.raises(ValueError, match="conversion"):
        validate_candidates(readings, candidates, {})


def test_load_gate_cannot_be_bypassed_by_direct_load(
    tmp_path: Path, monkeypatch
) -> None:
    import smart_prototype.boston_refresh.review as review
    from smart_prototype.boston_refresh.config import RefreshConfig
    from smart_prototype.boston_refresh.review import load_review

    monkeypatch.setattr(
        review, "connect", lambda *a, **k: pytest.fail("Database must not be reached")
    )
    config = RefreshConfig(
        run_id="gate", run_directory=tmp_path, quality_gate_required=True
    )
    with pytest.raises(FileNotFoundError):
        load_review(config)


def test_full_quality_gate_and_changed_validation_record(tmp_path: Path) -> None:
    from test_pipeline import make_run

    from smart_prototype.boston_refresh.artifacts import write_json
    from smart_prototype.boston_refresh.quality_gate import (
        check_quality,
        implementation_hashes,
        require_quality,
    )
    from smart_prototype.boston_refresh.review import export_review
    from smart_prototype.boston_refresh.runner import prepare

    config = make_run(tmp_path / "gate_full").model_copy(
        update={"quality_gate_required": True}
    )
    prepare(config)
    export_review(config)
    record = {"passed": True, "implementation_sha256": implementation_hashes()}
    write_json(config.run_directory / "update_validation.json", record)
    result = check_quality(config)
    assert result["passed"] and result["images_reconciled"] == 1
    require_quality(config)
    write_json(
        config.run_directory / "update_validation.json",
        {**record, "passed": False},
        immutable=False,
    )
    with pytest.raises(ValueError, match="changed"):
        require_quality(config)


@pytest.mark.asyncio
async def test_reader_resume(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    from contextlib import nullcontext

    import smart_prototype.boston_refresh.runner as runner
    from smart_prototype.boston_refresh.config import RefreshConfig

    observations = [
        {"observation_id": str(i), "source": "cartegraph"} for i in range(6)
    ]
    photos = [
        {
            "observation_id": str(i),
            "attachment_id": "photo",
            "sha256": str(i),
            "mime_type": "image/jpeg",
            "status": "downloaded",
            "folder": "cartegraph",
        }
        for i in range(6)
    ]
    config = RefreshConfig(
        run_id="resume", run_directory=tmp_path, concurrency=2, model_budget_usd=10
    )
    monkeypatch.setattr(runner, "inputs", lambda _: (observations, photos))
    monkeypatch.setattr(runner, "read_photo", lambda *a: b"photo")
    monkeypatch.setattr(runner, "init_gemini_client", lambda: nullcontext(None))
    calls = []

    async def assess(*args: object, **kwargs: object) -> dict:
        calls.append(1)
        await asyncio.sleep(0.01)
        return {
            "screening": {
                "key": "screen",
                "result": {"sign_present": "no", "relevant": "no"},
                "usage": {},
            },
            "reading": None,
        }

    monkeypatch.setattr(runner, "assess_image", assess)
    first = await runner.read_sources(config, limit=3)
    assert not first["complete"] and len(calls) == 3
    (tmp_path / "stop_requested.json").write_text("{}")
    stopped = await runner.read_sources(config)
    assert stopped["stopped"] and len(calls) == 3
    (tmp_path / "stop_requested.json").unlink()
    final = await runner.read_sources(config)
    assert final["complete"] and final["resumed_checkpoints"] == 3
    assert len(calls) == 6


@pytest.mark.asyncio
async def test_reader_retains_invalid_response_diagnostics(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from curb_utils.ai_client import GeminiOptions
    from sign_reader import evidence

    screen = evidence.Screening(
        sign_present="yes", relevant="yes", kind="regulatory_sign", reason="visible"
    )
    monkeypatch.setattr(
        evidence,
        "call_gemini_client_aio",
        AsyncMock(
            side_effect=[
                SimpleNamespace(parsed=screen, usage_metadata=None),
                SimpleNamespace(
                    parsed={"signs": "invalid"},
                    text='{"signs":"invalid"}',
                    usage_metadata=None,
                ),
            ]
        ),
    )
    result = await evidence.assess_image(
        None,
        b"image",
        "image/jpeg",
        screen_options=GeminiOptions(),
        reader_options=GeminiOptions(),
        cache_dir=tmp_path / "cache",
        diagnostics_dir=tmp_path / "errors",
        max_retries=0,
    )
    assert result["reading_error"] == "ValidationError"
    assert result["reading_error_detail"]["validation"][0]["loc"] == ("signs",)
    diagnostic = next((tmp_path / "errors").glob("*.json")).read_text()
    assert "response_text" in diagnostic and "invalid" in diagnostic
