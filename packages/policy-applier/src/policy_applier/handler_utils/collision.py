"""Collision rules: when a sign stops a policy that is still active in a pass.

A policy that is active stops at the first sign of a *colliding* policy. Two
policies collide when both are base policies (they define what a stretch of
curb is), they are not equivalent, not complements, and their time windows
overlap. Overlay policies (street cleaning, snow emergency, temporary
regulations, hydrants, bus stops) are designed to stack on a zone and never
collide. Policies emitted by the same sign (a bundle) never collide either;
that check needs the source sign and is done by the caller.
"""

import json
from datetime import date
from functools import lru_cache

# Keys that identify a particular reading of a sign rather than the regulation.
# Two policies that differ only in these keys are the same regulation.
VOLATILE_POLICY_KEYS = frozenset(
    {"policy_id", "curb_policy_id", "name", "description", "priority"}
)
VOLATILE_NESTED_KEYS = frozenset(
    {"rule_id", "time_span_id", "curb_policy_id", "name", "description"}
)

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MINUTES_PER_DAY = 24 * 60
MINUTES_PER_WEEK = 7 * MINUTES_PER_DAY
OVERLAY_PURPOSES = frozenset({"fire_hydrant", "bus_stop"})


def _clean(value: object) -> object:
    """Drop volatile and empty keys from nested policy parts."""
    if isinstance(value, dict):
        return {
            k: _clean(v)
            for k, v in value.items()
            if k not in VOLATILE_NESTED_KEYS and v is not None and v != []
        }
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def policy_key(policy: object) -> str:
    """Normalized identity of a policy: the regulation, not the reading.

    Rules and time spans are order independent, and ids, names, descriptions
    and priority are dropped.
    """
    if isinstance(policy, str):
        policy = json.loads(policy)
    if not isinstance(policy, dict):
        return json.dumps(policy, sort_keys=True)
    cleaned = {
        k: _clean(v)
        for k, v in policy.items()
        if k not in VOLATILE_POLICY_KEYS and v is not None and v != []
    }
    for list_key in ("rules", "time_spans", "rates"):
        if isinstance(cleaned.get(list_key), list):
            cleaned[list_key] = sorted(
                cleaned[list_key], key=lambda x: json.dumps(x, sort_keys=True)
            )
    return json.dumps(cleaned, sort_keys=True)


# ---------------------------------------------------------------------------
# Policy classification
# ---------------------------------------------------------------------------


def _rules(policy: dict) -> list[dict]:
    return policy.get("rules") or []


def _spans(policy: dict) -> list[dict]:
    return policy.get("time_spans") or []


def _as_set(value: object) -> frozenset:
    if value is None:
        return frozenset()
    if isinstance(value, str):
        return frozenset({value})
    return frozenset(value)


def is_prohibition(policy: dict) -> bool:
    rules = _rules(policy)
    return bool(rules) and all(
        str(r.get("activity", "")).startswith("no ") for r in rules
    )


def is_parking_allowance(policy: dict) -> bool:
    """General parking: every rule allows parking and none is limited to some
    user classes (exceptions such as resident permits are allowed). Such a sign
    usually restates a meter's time limit, without its rate."""
    rules = _rules(policy)
    return bool(rules) and all(
        r.get("activity") == "parking" and not r.get("user_classes") for r in rules
    )


def is_user_specific(policy: dict) -> bool:
    return any(
        r.get("user_classes") or r.get("user_classes_except") or r.get("purposes")
        for r in _rules(policy)
    )


def _is_blanket_span(span: dict) -> bool:
    days = _as_set(span.get("days_of_week")) or frozenset(DAYS)
    start = span.get("time_of_day_start") or "00:00"
    end = span.get("time_of_day_end") or "00:00"
    months = _as_set(span.get("months"))
    return (
        days == frozenset(DAYS)
        and start in {"00:00", "00:01"}
        and end in {"00:00", "23:59", "24:00"}
        and (not months or months == frozenset(range(1, 13)))
        and not span.get("weeks_of_month")
        and not span.get("days_of_month")
        and not span.get("designated_period")
        and not span.get("start_date")
        and not span.get("end_date")
    )


def is_time_specific(policy: dict) -> bool:
    return any(not _is_blanket_span(s) for s in _spans(policy))


def is_overlay(policy: dict) -> bool:
    """Overlay policies stack on a zone and never collide.

    - non-sign features (fire hydrants, bus stops), by purpose;
    - temporary regulations (a span with a start or end date);
    - prohibitions that apply only during designated periods
      (snow emergency, school days), whatever their purposes;
    - time-specific general prohibitions (CDS 30-39), e.g. street cleaning.
    """
    rules = _rules(policy)
    spans = _spans(policy)
    if any(_as_set(r.get("purposes")) & OVERLAY_PURPOSES for r in rules):
        return True
    if any(s.get("start_date") or s.get("end_date") for s in spans):
        return True
    if not is_prohibition(policy):
        return False
    if spans and all(s.get("designated_period") for s in spans):
        return True
    return not is_user_specific(policy) and is_time_specific(policy)


def are_complements(a: dict, b: dict) -> bool:
    """Two halves of one "except X" regulation, split across two policies.

    Same time window, and one targets user class X while the other targets
    everyone except X (or both except X, with different activities).
    """
    if policy_key({"time_spans": _spans(a)}) != policy_key({"time_spans": _spans(b)}):
        return False

    def users(p: dict, field: str) -> frozenset:
        return frozenset().union(*(_as_set(r.get(field)) for r in _rules(p)))

    only_a, except_a = users(a, "user_classes"), users(a, "user_classes_except")
    only_b, except_b = users(b, "user_classes"), users(b, "user_classes_except")
    if only_a and only_a == except_b:
        return True
    if only_b and only_b == except_a:
        return True
    activities_a = {r.get("activity") for r in _rules(a)}
    activities_b = {r.get("activity") for r in _rules(b)}
    return bool(except_a) and except_a == except_b and activities_a != activities_b


# ---------------------------------------------------------------------------
# Time windows
# ---------------------------------------------------------------------------


def _minutes(hhmm: str) -> int:
    hours, minutes = str(hhmm).split(":")[:2]
    return int(hours) * 60 + int(minutes)


def _week_intervals(span: dict) -> list[tuple[int, int]]:
    """Minute-of-week intervals [start, end) covered by a span.

    Start is inclusive, end exclusive; an end at or before the start wraps
    past midnight into the next day (00:00-00:00 is the whole day).
    """
    days = span.get("days_of_week") or list(DAYS)
    if isinstance(days, str):
        days = [days]
    start = _minutes(span.get("time_of_day_start") or "00:00")
    end = _minutes(span.get("time_of_day_end") or "00:00")
    length = end - start if end > start else MINUTES_PER_DAY - start + end
    intervals = []
    for day in days:
        if day not in DAYS:
            continue
        lo = DAYS.index(day) * MINUTES_PER_DAY + start
        hi = lo + length
        if hi <= MINUTES_PER_WEEK:
            intervals.append((lo, hi))
        else:  # Sunday night into Monday morning
            intervals.append((lo, MINUTES_PER_WEEK))
            intervals.append((0, hi - MINUTES_PER_WEEK))
    return intervals


def _date_range(span: dict) -> tuple[date, date]:
    lo = span.get("start_date")
    hi = span.get("end_date")
    return (
        date.fromisoformat(str(lo)[:10]) if lo else date.min,
        date.fromisoformat(str(hi)[:10]) if hi else date.max,
    )


def _spans_overlap(a: dict, b: dict) -> bool:
    for field in ("months", "weeks_of_month", "days_of_month"):
        set_a, set_b = _as_set(a.get(field)), _as_set(b.get(field))
        if set_a and set_b and not (set_a & set_b):
            return False
    a_lo, a_hi = _date_range(a)
    b_lo, b_hi = _date_range(b)
    if a_hi < b_lo or b_hi < a_lo:
        return False
    return any(
        lo_a < hi_b and lo_b < hi_a
        for lo_a, hi_a in _week_intervals(a)
        for lo_b, hi_b in _week_intervals(b)
    )


def time_windows_overlap(a: dict, b: dict) -> bool:
    """True when any span of one policy shares a minute with any span of the
    other. A policy without time spans is in effect at all times."""
    spans_a = _spans(a) or [{}]
    spans_b = _spans(b) or [{}]
    return any(_spans_overlap(x, y) for x in spans_a for y in spans_b)


# ---------------------------------------------------------------------------
# Collision
# ---------------------------------------------------------------------------


@lru_cache(maxsize=None)
def keys_collide(key_a: str, key_b: str) -> bool:
    """Collision test on two normalized policy keys (see policy_key)."""
    if key_a == key_b:
        return False
    a, b = json.loads(key_a), json.loads(key_b)
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    if is_overlay(a) or is_overlay(b):
        return False
    if are_complements(a, b):
        return False
    return time_windows_overlap(a, b)


def policies_collide(a: dict | str, b: dict | str) -> bool:
    """Collision test on two policies (dicts or JSON strings)."""
    key_a, key_b = policy_key(a), policy_key(b)
    if key_a > key_b:
        key_a, key_b = key_b, key_a
    return keys_collide(key_a, key_b)
