"""Weekly schedule subtraction for Boston curb policy reconciliation."""

import pytest
from curb_utils.policy_composition import UnsupportedSchedule, subtract_time_spans

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def span(start: str = "08:00", end: str = "18:00", **qualifiers: object) -> dict:
    return {
        "days_of_week": DAYS,
        "time_of_day_start": start,
        "time_of_day_end": end,
        **qualifiers,
    }


def coverage(spans: list[dict]) -> set[tuple[str, int]]:
    """Evaluate resulting weekly spans independently at minute resolution."""
    result = set()
    for item in spans:
        start_h, start_m = map(int, item["time_of_day_start"].split(":"))
        end_h, end_m = map(int, item["time_of_day_end"].split(":"))
        end = end_h * 60 + end_m or 24 * 60
        for day in item["days_of_week"]:
            for minute in range(start_h * 60 + start_m, end):
                result.add((day, minute))
    return result


def test_overnight_subtraction_carries_into_following_day_and_wraps_week() -> None:
    residual, changed = subtract_time_spans(
        [span("22:00", "02:00", days_of_week=["sun"])],
        [span("23:00", "01:00", days_of_week=["sun"])],
    )
    assert changed
    assert coverage(residual) == (
        {("sun", minute) for minute in range(1320, 1380)}
        | {("mon", minute) for minute in range(60, 120)}
    )


def test_qualified_matching_calendar_subtraction_preserves_qualifiers() -> None:
    qualifiers = {
        "months": [4, 5],
        "weeks_of_month": [2, 4],
        "designated_period": ["school days"],
    }
    residual, changed = subtract_time_spans(
        [span(**qualifiers)], [span("09:00", "17:00", **qualifiers)]
    )
    assert changed
    for item in residual:
        assert all(item[key] == value for key, value in qualifiers.items())


def test_qualified_window_cannot_remove_an_unqualified_baseline() -> None:
    with pytest.raises(UnsupportedSchedule, match="calendar qualifiers differ"):
        subtract_time_spans(None, [span(months=[4])])


def test_disjoint_months_leave_the_baseline_unchanged() -> None:
    baseline = [span(months=[4])]
    residual, changed = subtract_time_spans(baseline, [span(months=[5])])
    assert not changed
    assert residual == baseline


def test_qualified_overnight_is_blocked_because_calendar_anchor_is_uncertain() -> None:
    with pytest.raises(UnsupportedSchedule, match="anchor"):
        subtract_time_spans([span("22:00", "02:00", months=[4])], [span()])


def test_all_day_residuals_use_valid_midnight_and_keep_exact_weekly_coverage() -> None:
    from sign_reader.models.timespan import TimeSpan

    residual, changed = subtract_time_spans(
        None, [span("09:00", "17:00", days_of_week=["mon"])]
    )
    assert changed
    for item in residual:
        TimeSpan.model_validate(item)
        assert item["time_of_day_end"] != "24:00"
    assert coverage(residual) == {
        (day, minute)
        for day in DAYS
        for minute in range(1440)
        if day != "mon" or not 540 <= minute < 1020
    }


def test_qualified_residual_ending_at_midnight_can_be_composed_again() -> None:
    from sign_reader.models.timespan import TimeSpan

    qualifiers = {"months": [4, 5], "weeks_of_month": [2]}
    residual, changed = subtract_time_spans(
        [span("00:00", "00:00", **qualifiers)],
        [span("09:00", "17:00", **qualifiers)],
    )
    assert changed
    for item in residual:
        TimeSpan.model_validate(item)
    second, changed = subtract_time_spans(
        residual, [span("17:00", "00:00", **qualifiers)]
    )
    assert changed
    assert all(item["months"] == [4, 5] for item in second)
    assert coverage(second) == {(day, minute) for day in DAYS for minute in range(540)}
