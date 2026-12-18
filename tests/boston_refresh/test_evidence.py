import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from curb_utils.ai_client import GeminiOptions
from sign_reader import evidence

from smart_prototype.boston_refresh.reconcile import (
    REQUIRED,
    compile_policy,
    compose_interval,
    merge_fields,
)


def complete_fields(**changes: object) -> list[dict]:
    values = {
        "activity": "loading",
        "arrow": "left",
        "days_of_week": ["mon"],
        "time_of_day_start": "09:00",
        "time_of_day_end": "17:00",
    }
    values.update(changes)
    return [
        {
            "name": name,
            "status": "readable" if name in values else "not_printed",
            "value_json": json.dumps(values.get(name)),
            "visible_text": str(values[name]) if name in values else "",
        }
        for name in sorted(REQUIRED)
    ]


def observation(fields: list[dict], key: str = "one") -> dict:
    return {"evidence_id": key, "fields": fields, "whole_face_visible": True}


def test_partial_hours_do_not_become_all_day() -> None:
    fields = complete_fields()
    for field in fields:
        if field["name"] == "time_of_day_end":
            field.update(status="unreadable", value_json="null", visible_text="")
    merged, _ = merge_fields([observation(fields)])
    policy, issues = compile_policy(merged)
    assert policy is None
    assert "unknown:time_of_day_end" in issues


def test_complementary_fields_merge_with_individual_provenance() -> None:
    first, second = complete_fields(), complete_fields()
    for fields, missing in ((first, "arrow"), (second, "time_of_day_end")):
        for field in fields:
            if field["name"] == missing:
                field.update(status="unreadable", value_json="null", visible_text="")
    merged, _ = merge_fields(
        [observation(first, "photo1"), observation(second, "photo2")]
    )
    assert merged["arrow"]["sources"] == ["photo2"]
    assert merged["time_of_day_end"]["sources"] == ["photo1"]
    policy, issues = compile_policy(merged)
    assert policy is not None and not issues


def test_conflicting_credible_fields_do_not_choose_source() -> None:
    merged, audit = merge_fields(
        [
            observation(complete_fields(), "cartegraph"),
            observation(complete_fields(time_of_day_end="18:00"), "survey"),
        ]
    )
    assert "time_of_day_end" not in merged
    assert any(a["action"] == "unresolved" for a in audit)


def test_cropped_sign_cannot_establish_absence() -> None:
    record = observation(complete_fields())
    record["whole_face_visible"] = False
    fields, _ = merge_fields([record])
    assert compile_policy(fields)[0] is None


@pytest.mark.parametrize(
    "relevance,present,expected",
    [
        ("uncertain", "uncertain", True),
        ("yes", "yes", True),
        ("no", "yes", False),
        ("yes", "no", False),
    ],
)
def test_relaxed_screening(relevance, present, expected) -> None:
    screen = evidence.Screening(
        relevant=relevance,
        sign_present=present,
        kind="uncertain",
        quality_issues=["unreadable hours"],
        reason="partial sign",
    )
    assert screen.should_read is expected


@pytest.mark.asyncio
async def test_single_screen_then_reader_and_cache(monkeypatch, tmp_path) -> None:
    screen = evidence.Screening(
        sign_present="yes",
        relevant="yes",
        kind="regulatory_sign",
        reason="type readable; schedule unclear",
    )
    call = AsyncMock(
        side_effect=[
            SimpleNamespace(parsed=screen, usage_metadata=None),
            SimpleNamespace(
                parsed=evidence.ImageEvidence(signs=[]), usage_metadata=None
            ),
        ]
    )
    monkeypatch.setattr(evidence, "call_gemini_client_aio", call)
    opts = GeminiOptions(model="gemini-3.8-flash", thinking_level="HIGH")
    args = dict(
        client=object(),
        image_bytes=b"image",
        mime_type="image/jpeg",
        screen_options=opts,
        reader_options=opts,
        cache_dir=tmp_path,
    )
    result = await evidence.assess_image(**args)
    assert result["reading"] is not None
    assert call.await_count == 2
    cached = await evidence.assess_image(**args)
    assert call.await_count == 2 and cached["reading"]["cache_hit"]
    # A different image must not reuse an earlier reading.
    call.side_effect = [
        SimpleNamespace(parsed=screen, usage_metadata=None),
        SimpleNamespace(parsed=evidence.ImageEvidence(signs=[]), usage_metadata=None),
    ]
    await evidence.assess_image(**{**args, "image_bytes": b"different"})
    assert call.await_count == 4


@pytest.mark.asyncio
async def test_invalid_screen_is_an_error_not_unusable(monkeypatch, tmp_path) -> None:
    call = AsyncMock(return_value=SimpleNamespace(parsed=None))
    monkeypatch.setattr(evidence, "call_gemini_client_aio", call)
    with pytest.raises(ValueError, match="structured evidence"):
        await evidence.assess_image(
            object(),
            b"image",
            "image/jpeg",
            screen_options=GeminiOptions(),
            reader_options=GeminiOptions(),
            cache_dir=tmp_path,
            max_retries=0,
        )
    assert not list(tmp_path.glob("*.json"))


def policy(identity: str, start: str, end: str, minutes: int) -> dict:
    return {
        "policy_id": identity,
        "priority": 4,
        "rules": [
            {"activity": "loading", "max_stay": minutes, "max_stay_unit": "minute"}
        ],
        "time_spans": [
            {
                "days_of_week": ["mon"],
                "time_of_day_start": start,
                "time_of_day_end": end,
            }
        ],
    }


def test_quality_precedence_preserves_residual_times() -> None:
    baseline, better = (
        policy("a", "08:00", "18:00", 15),
        policy("b", "09:00", "17:00", 30),
    )
    output, audit = compose_interval(
        [baseline, better],
        {
            "a": {"reliability": 2, "completeness": 10},
            "b": {"reliability": 3, "completeness": 10},
        },
    )
    remaining = next(p for p in output if p["rules"][0]["max_stay"] == 15)
    assert [
        (s["time_of_day_start"], s["time_of_day_end"]) for s in remaining["time_spans"]
    ] == [("08:00", "09:00"), ("17:00", "18:00")]
    assert any(a["action"] == "superseded_overlap" for a in audit)


def test_equal_quality_disagreement_withholds_only_overlap() -> None:
    output, audit = compose_interval(
        [policy("a", "08:00", "18:00", 15), policy("b", "09:00", "17:00", 30)],
        {key: {"reliability": 2, "completeness": 10} for key in ("a", "b")},
    )
    assert len(output) == 1
    assert any(a["action"] == "unresolved" for a in audit)


def test_asset_policy_is_protected_and_equivalent_refs_survive() -> None:
    first = policy("a", "08:00", "18:00", 15)
    duplicate = {**first, "policy_id": "b"}
    hydrant = {"priority": 1, "rules": [{"activity": "no stopping"}]}
    output, audit = compose_interval(
        [first, duplicate, hydrant],
        {key: {"reliability": 2, "completeness": 10} for key in ("a", "b")},
    )
    assert len(output) == 2 and hydrant in output
    assert any(a.get("source_candidates") == ["a", "b"] for a in audit)


def test_three_way_equal_conflicts_are_order_independent() -> None:
    from itertools import permutations

    values = [policy(str(n), "08:00", "18:00", n) for n in (10, 15, 30)]
    candidates = {str(n): {"reliability": 2, "completeness": 17} for n in (10, 15, 30)}
    for order in permutations(values):
        output, audit = compose_interval(list(order), candidates)
        assert not output
        assert len(audit) == 3
        assert all(entry["action"] == "unresolved" for entry in audit)
