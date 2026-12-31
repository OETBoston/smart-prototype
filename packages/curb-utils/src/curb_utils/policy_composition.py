"""Compare curb rules and subtract overlapping weekly schedules for review."""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY = 24 * 60
_WEEK = 7 * _DAY
_METADATA = {"policy_id", "name", "description", "published_date"}
_SELECTORS = ("user_classes", "user_classes_except", "purposes")
_QUALIFIERS = ("months", "weeks_of_month", "designated_period")
_SPAN_FIELDS = {*_QUALIFIERS, "days_of_week", "time_of_day_start", "time_of_day_end"}
_RULE_FIELDS = {"activity", "max_stay", "max_stay_unit", *_SELECTORS}
_ACTIVITIES = {
    "parking",
    "no parking",
    "loading",
    "no loading",
    "stopping",
    "no stopping",
}


class UnsupportedSchedule(ValueError):
    """A schedule cannot be transformed without making a calendar assumption."""


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _canonical(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: _canonical(item)
            for key, item in sorted(value.items())
            if item is not None and item != []
        }
    if isinstance(value, list):
        unique = {_json(_canonical(item)): _canonical(item) for item in value}
        return [unique[key] for key in sorted(unique)]
    return value


def _rule(rule: dict) -> dict:
    value = _canonical(rule)
    if value.get("max_stay") is not None:
        stay = value["max_stay"]
        if (
            isinstance(stay, bool)
            or not isinstance(stay, (int, float))
            or stay <= 0
            or value.get("max_stay_unit") not in {"minute", "hour"}
        ):
            raise ValueError("invalid max_stay or max_stay_unit")
        if value["max_stay_unit"] == "hour":
            stay *= 60
        value.update(max_stay=stay, max_stay_unit="minute")
    else:
        value.pop("max_stay_unit", None)
    return value


def _minute(value: str | None, default: int) -> int:
    if value is None:
        return default
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[01]\d|2[0-4]):[0-5]\d", value
    ):
        raise UnsupportedSchedule("invalid time of day")
    hour, minute = map(int, value.split(":"))
    result = hour * 60 + minute
    if result > _DAY:
        raise UnsupportedSchedule("invalid time of day")
    return result


def _merge(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if start == end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _groups(spans: list[dict] | None) -> dict[str, tuple[dict, list[tuple[int, int]]]]:
    groups: dict[str, tuple[dict, list[tuple[int, int]]]] = {}
    for raw in spans or [{}]:
        if not isinstance(raw, dict):
            raise UnsupportedSchedule("time spans must be objects")
        span = _canonical(raw)
        if set(span) - _SPAN_FIELDS:
            raise UnsupportedSchedule("unsupported calendar fields")
        qualifiers = {key: span[key] for key in _QUALIFIERS if key in span}
        for key, limit in (("months", 12), ("weeks_of_month", 5)):
            values = qualifiers.get(key)
            if values is not None:
                if not isinstance(values, list) or any(
                    isinstance(item, bool)
                    or not isinstance(item, int)
                    or not 1 <= item <= limit
                    for item in values
                ):
                    raise UnsupportedSchedule(f"invalid {key}")
                if set(values) == set(range(1, limit + 1)):
                    qualifiers.pop(key)
        designated = qualifiers.get("designated_period")
        if designated is not None and (
            not isinstance(designated, list)
            or any(not isinstance(x, str) for x in designated)
        ):
            raise UnsupportedSchedule("invalid designated_period")
        days = span.get("days_of_week", list(_DAYS))
        if not isinstance(days, list) or any(day not in _DAYS for day in days):
            raise UnsupportedSchedule("invalid days_of_week")
        start = _minute(span.get("time_of_day_start"), 0)
        end = _minute(span.get("time_of_day_end"), _DAY)
        if start == end == 0:
            end = _DAY
        elif start == end or start == _DAY:
            raise UnsupportedSchedule("ambiguous empty time span")
        overnight = end < start
        if overnight and end != 0 and qualifiers:
            raise UnsupportedSchedule(
                "overnight calendar qualifiers need anchor review"
            )
        key = _json(qualifiers)
        if key not in groups:
            groups[key] = (qualifiers, [])
        for day in days:
            offset = _DAYS.index(day) * _DAY
            finish = offset + end + (_DAY if overnight else 0)
            groups[key][1].append((offset + start, min(finish, _WEEK)))
            if finish > _WEEK:
                groups[key][1].append((0, finish - _WEEK))
    return {
        key: (qualifiers, _merge(intervals))
        for key, (qualifiers, intervals) in groups.items()
    }


def _overlap(left: list[tuple[int, int]], right: list[tuple[int, int]]) -> bool:
    return any(max(a, c) < min(b, d) for a, b in left for c, d in right)


def _disjoint_calendar(left: dict, right: dict) -> bool:
    return any(
        key in left and key in right and not set(left[key]) & set(right[key])
        for key in ("months", "weeks_of_month")
    )


def _subtract(
    left: list[tuple[int, int]], right: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    remaining = list(left)
    for start, end in right:
        result = []
        for a, b in remaining:
            if end <= a or start >= b:
                result.append((a, b))
            else:
                if a < start:
                    result.append((a, start))
                if end < b:
                    result.append((end, b))
        remaining = result
    return remaining


def _spans(groups: dict[str, tuple[dict, list[tuple[int, int]]]]) -> list[dict]:
    spans: list[dict] = []
    for key in sorted(groups):
        qualifiers, intervals = groups[key]
        times: dict[tuple[int, int], list[str]] = {}
        for start, end in intervals:
            for day in range(start // _DAY, (end - 1) // _DAY + 1):
                a, b = max(start, day * _DAY) % _DAY, min(end - day * _DAY, _DAY)
                times.setdefault((a, b), []).append(_DAYS[day])
        for (a, b), days in sorted(times.items()):
            span = deepcopy(qualifiers)
            span.update(
                days_of_week=days,
                time_of_day_start=f"{a // 60:02}:{a % 60:02}",
                time_of_day_end=f"{(b % _DAY) // 60:02}:{b % 60:02}",
            )
            spans.append(span)
    return spans


def subtract_time_spans(
    baseline: list[dict] | None, survey: list[dict] | None
) -> tuple[list[dict], bool]:
    """Return exact residual spans and whether any overlap was removed.

    Missing/empty spans mean all time, as in existing policy serialization. An empty
    *result* means no baseline rule remains, never an all-time replacement policy.
    Different overlapping calendar qualifiers fail closed. Unqualified survey spans
    can subtract from qualified baseline spans because they apply on every date.
    """
    before, incoming = _groups(baseline), _groups(survey)
    result = deepcopy(before)
    changed = False
    for key, (qualifiers, intervals) in before.items():
        remaining = intervals
        for other_key, (other_qualifiers, other_intervals) in incoming.items():
            if not _overlap(remaining, other_intervals):
                continue
            if _disjoint_calendar(qualifiers, other_qualifiers):
                continue
            if key != other_key and other_qualifiers:
                raise UnsupportedSchedule("overlapping calendar qualifiers differ")
            remaining = _subtract(remaining, other_intervals)
        result[key] = (qualifiers, remaining)
        changed |= remaining != intervals
    return _spans(result), changed


def policy_fingerprint(policy: dict) -> str:
    """Stable semantic identity, including priority; excludes display/ID metadata."""
    semantic = {key: value for key, value in policy.items() if key not in _METADATA}
    semantic["rules"] = [_rule(rule) for rule in semantic.get("rules", [])]
    try:
        semantic["time_spans"] = _spans(_groups(semantic.get("time_spans")))
    except UnsupportedSchedule:
        # Unsupported schedules may be deduplicated only when their raw semantics
        # are equal. They must still pass review before any precedence operation.
        pass
    return hashlib.sha256(_json(_canonical(semantic)).encode()).hexdigest()


def _relation(baseline: dict, survey: dict) -> str:
    if _rule(baseline) == _rule(survey):
        return "compatible"
    for left, right in ((baseline, survey), (survey, baseline)):
        users = set(left.get("user_classes") or [])
        if users and users <= set(right.get("user_classes_except") or []):
            return "compatible"
    purposes = set(baseline.get("purposes") or [])
    other_purposes = set(survey.get("purposes") or [])
    if purposes and other_purposes and not purposes & other_purposes:
        return "compatible"
    if any(
        _canonical(baseline.get(key) or []) != _canonical(survey.get(key) or [])
        for key in _SELECTORS
    ):
        return "unequal overlapping user/purpose selectors"
    if (set(baseline) | set(survey)) - _RULE_FIELDS:
        return "unsupported rule fields"
    left, right = baseline.get("activity", ""), survey.get("activity", "")
    if left not in _ACTIVITIES or right not in _ACTIVITIES:
        return "unsupported activity"
    if left.removeprefix("no ") != right.removeprefix("no "):
        return "cross-activity conflict needs review"
    if left != right:
        return "conflict"
    if not left.startswith("no ") and (
        _rule(baseline).get("max_stay") != _rule(survey).get("max_stay")
    ):
        return "conflict"
    return "unsupported bundled rule semantics"


def _possibly_overlaps(baseline: list[dict] | None, survey: list[dict] | None) -> bool:
    try:
        before, incoming = _groups(baseline), _groups(survey)
    except UnsupportedSchedule:
        return True
    return any(
        not _disjoint_calendar(qualifiers, other_qualifiers)
        and _overlap(intervals, other_intervals)
        for qualifiers, intervals in before.values()
        for other_qualifiers, other_intervals in incoming.values()
    )
