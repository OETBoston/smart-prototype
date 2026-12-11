"""Unit tests for collision rules, the in-pass collision stop and the
resolution between the forward and the backward pass."""

import pandas as pd
import pytest
from policy_applier.core import process_single_blockface
from policy_applier.handler_utils import Direction, run_policy_pass
from policy_applier.handler_utils.collision import (
    are_complements,
    is_overlay,
    policies_collide,
    policy_key,
    time_windows_overlap,
)
from policy_applier.handler_utils.handler import LocationPolicy, source_bundles
from policy_applier.handler_utils.policy_defaults import FIRE_HYDRANT_POLICY
from policy_applier.handler_utils.resolution import resolve_passes

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri"]

NO_PARKING = {"rules": [{"activity": "no parking"}], "priority": 3}
NO_STOPPING = {"rules": [{"activity": "no stopping"}], "priority": 1}
NO_STOPPING_EXCEPT_BUS = {
    "rules": [{"activity": "no stopping", "user_classes_except": ["bus"]}],
    "priority": 1,
}
NO_STOPPING_RUSH_HOUR = {
    "rules": [{"activity": "no stopping"}],
    "time_spans": [
        {
            "days_of_week": ["mon", "tue", "wed", "thu", "fri"],
            "time_of_day_start": "07:00",
            "time_of_day_end": "09:00",
        }
    ],
    "priority": 1,
}
TWO_HOUR = {
    "rules": [{"activity": "parking", "max_stay": 2, "max_stay_unit": "hour"}],
    "time_spans": [
        {
            "days_of_week": WEEKDAYS + ["sat"],
            "time_of_day_start": "08:00",
            "time_of_day_end": "18:00",
        }
    ],
    "priority": 80,
}
ONE_HOUR = {
    "rules": [{"activity": "parking", "max_stay": 1, "max_stay_unit": "hour"}],
    "time_spans": TWO_HOUR["time_spans"],
    "priority": 80,
}
RESIDENT_NIGHT = {
    "rules": [{"activity": "parking", "user_classes": ["resident_permit"]}],
    "time_spans": [{"time_of_day_start": "18:00", "time_of_day_end": "08:00"}],
    "priority": 40,
}
STREET_CLEANING = {
    "rules": [{"activity": "no parking"}],
    "time_spans": [
        {
            "days_of_week": ["tue"],
            "time_of_day_start": "02:00",
            "time_of_day_end": "06:00",
        }
    ],
    "priority": 35,
}
SNOW_EMERGENCY_TAGGED = {
    "rules": [{"activity": "no parking", "purposes": ["emergency_use"]}],
    "time_spans": [{"designated_period": "snow emergency"}],
    "priority": 53,
}
RES_SPAN = [
    {"days_of_week": WEEKDAYS, "time_of_day_start": "08:00", "time_of_day_end": "18:00"}
]
RES_ONLY = {
    "rules": [{"activity": "parking", "user_classes": ["resident_permit"]}],
    "time_spans": RES_SPAN,
    "priority": 40,
}
TWO_HOUR_EXCEPT_RES = {
    "rules": [
        {
            "activity": "parking",
            "max_stay": 2,
            "max_stay_unit": "hour",
            "user_classes_except": ["resident_permit"],
        }
    ],
    "time_spans": RES_SPAN,
    "priority": 40,
}


def with_id(policy: dict, policy_id: str) -> dict:
    return {**policy, "policy_id": policy_id}


class TestPolicyKey:
    def test_ignores_reading_ids_and_priority(self) -> None:
        a = with_id(TWO_HOUR, "a") | {"priority": 80, "name": "x"}
        b = with_id(TWO_HOUR, "b") | {"priority": 81}
        assert policy_key(a) == policy_key(b)

    def test_different_regulations_differ(self) -> None:
        assert policy_key(TWO_HOUR) != policy_key(ONE_HOUR)


class TestClassification:
    @pytest.mark.parametrize(
        "policy", [STREET_CLEANING, SNOW_EMERGENCY_TAGGED, FIRE_HYDRANT_POLICY]
    )
    def test_overlays(self, policy: dict) -> None:
        assert is_overlay(policy)

    @pytest.mark.parametrize(
        "policy", [NO_PARKING, NO_STOPPING, TWO_HOUR, RES_ONLY, TWO_HOUR_EXCEPT_RES]
    )
    def test_base(self, policy: dict) -> None:
        assert not is_overlay(policy)

    def test_complements(self) -> None:
        assert are_complements(RES_ONLY, TWO_HOUR_EXCEPT_RES)
        assert not are_complements(RES_ONLY, TWO_HOUR)


class TestTimeOverlap:
    def test_wrapping_span_overlaps_morning(self) -> None:
        morning = {
            "time_spans": [{"time_of_day_start": "07:00", "time_of_day_end": "07:30"}]
        }
        assert time_windows_overlap(RESIDENT_NIGHT, morning)

    def test_touching_ends_do_not_overlap(self) -> None:
        assert not time_windows_overlap(TWO_HOUR, RESIDENT_NIGHT)

    def test_sunday_night_wraps_into_monday(self) -> None:
        sunday_night = {
            "time_spans": [
                {
                    "days_of_week": ["sun"],
                    "time_of_day_start": "22:00",
                    "time_of_day_end": "02:00",
                }
            ]
        }
        monday_early = {
            "time_spans": [
                {
                    "days_of_week": ["mon"],
                    "time_of_day_start": "01:00",
                    "time_of_day_end": "03:00",
                }
            ]
        }
        assert time_windows_overlap(sunday_night, monday_early)

    def test_disjoint_months(self) -> None:
        summer = {"time_spans": [{"months": [6, 7, 8]}]}
        winter = {"time_spans": [{"months": [12, 1, 2]}]}
        assert not time_windows_overlap(summer, winter)


class TestCollide:
    @pytest.mark.parametrize(
        ("a", "b", "expected"),
        [
            (NO_PARKING, TWO_HOUR, True),
            (TWO_HOUR, ONE_HOUR, True),
            (NO_STOPPING, NO_PARKING, True),
            (TWO_HOUR, RESIDENT_NIGHT, False),  # disjoint windows
            (TWO_HOUR, STREET_CLEANING, False),  # overlay
            (TWO_HOUR, FIRE_HYDRANT_POLICY, False),  # overlay despite priority 1
            (RES_ONLY, TWO_HOUR_EXCEPT_RES, False),  # complements
            (with_id(TWO_HOUR, "a"), with_id(TWO_HOUR, "b"), False),  # equivalent
            (NO_STOPPING, NO_STOPPING_EXCEPT_BUS, True),
            (NO_STOPPING_RUSH_HOUR, NO_STOPPING_EXCEPT_BUS, False),  # time-limited
        ],
    )
    def test_pairs(self, a: dict, b: dict, expected: bool) -> None:
        assert policies_collide(a, b) is expected
        assert policies_collide(b, a) is expected


def events(*rows: tuple) -> pd.DataFrame:
    """Rows: ("seg", id) or ("arrow", loc, policy, direction, source[, fixed[,
    explicit]]); a list of rows (see `no_arrow`) is flattened."""
    records = []
    flat = [r for row in rows for r in (row if isinstance(row, list) else [row])]
    for row in flat:
        if row[0] == "seg":
            records.append(["segment", row[1], None, None, None, False, False])
        else:
            _, loc, policy, direction, source, *rest = row
            fixed = bool(rest and rest[0])
            explicit = rest[1] if len(rest) > 1 else True
            records.append(["arrow", loc, policy, direction, source, fixed, explicit])
    return pd.DataFrame(
        records,
        columns=[
            "type",
            "id",
            "policy",
            "direction",
            "source",
            "fixed_extent",
            "explicit",
        ],
    )


def no_arrow(loc: str, policy: dict, source: str) -> list[tuple]:
    """A sign without an arrow: applies both ways, by inference."""
    return [
        ("arrow", loc, policy, Direction.TOWARD, source, False, False),
        ("arrow", loc, policy, Direction.AWAY, source, False, False),
    ]


def resolved(ev: pd.DataFrame) -> dict[str, list[str]]:
    """Both passes plus their resolution, as in `process_single_blockface`."""
    fwd = run_policy_pass(ev)
    rev = ev.iloc[::-1].reset_index(drop=True)
    rev["direction"] = rev["direction"].replace(
        {Direction.TOWARD: Direction.AWAY, Direction.AWAY: Direction.TOWARD}
    )
    bwd = run_policy_pass(rev)
    order = ev.loc[ev["type"] == "segment", "id"].tolist()
    return coverage(resolve_passes(fwd, bwd, order, source_bundles(ev)))


def coverage(df: pd.DataFrame) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for segment, policy in zip(df["segment"], df["policy"], strict=True):
        out.setdefault(segment, []).append(policy_key(policy))
    return {k: sorted(v) for k, v in out.items()}


AWAY, TOWARD = Direction.AWAY, Direction.TOWARD


class TestRunPolicyPass:
    def test_closing_sign_from_another_reading_closes(self) -> None:
        ev = events(
            ("arrow", "L1", with_id(TWO_HOUR, "a"), AWAY, "s1"),
            ("seg", "s0"),
            ("arrow", "L2", with_id(TWO_HOUR, "b"), TOWARD, "s2"),
            ("seg", "s1"),
        )
        for flag in (False, True):
            cov = coverage(run_policy_pass(ev, stop_on_collision=flag))
            assert cov == {"s0": [policy_key(TWO_HOUR)]}

    def test_open_ended_policy_stops_at_colliding_sign(self) -> None:
        ev = events(
            ("arrow", "L1", NO_PARKING, AWAY, "s1"),
            ("seg", "s0"),
            ("arrow", "L2", TWO_HOUR, AWAY, "s2"),
            ("seg", "s1"),
        )
        on = coverage(run_policy_pass(ev, stop_on_collision=True))
        off = coverage(run_policy_pass(ev, stop_on_collision=False))
        assert on["s1"] == [policy_key(TWO_HOUR)]
        assert off["s1"] == sorted([policy_key(NO_PARKING), policy_key(TWO_HOUR)])

    def test_overlay_does_not_stop(self) -> None:
        ev = events(
            ("arrow", "L1", TWO_HOUR, AWAY, "s1"),
            ("arrow", "L2", STREET_CLEANING, AWAY, "s2"),
            ("seg", "s0"),
        )
        cov = coverage(run_policy_pass(ev))
        assert policy_key(TWO_HOUR) in cov["s0"]

    def test_bundle_restated_by_one_policy_does_not_stop(self) -> None:
        # Sign s1 emits both halves; a later sign repeats only one of them.
        ev = events(
            ("arrow", "L1", RES_ONLY, AWAY, "s1"),
            ("arrow", "L1", TWO_HOUR_EXCEPT_RES | {"time_spans": RES_SPAN}, AWAY, "s1"),
            ("seg", "s0"),
            ("arrow", "L2", with_id(RES_ONLY, "x"), AWAY, "s2"),
            ("seg", "s1"),
        )
        cov = coverage(run_policy_pass(ev))
        assert len(cov["s1"]) == 2

    def test_meter_is_neither_stopped_nor_stops(self) -> None:
        meter = TWO_HOUR | {"rules": [{"activity": "parking", "rate": {"rate": 200}}]}
        ev = events(
            ("arrow", "L1", meter, AWAY, "m1", True),
            ("arrow", "L1", NO_PARKING, AWAY, "s1"),
            ("seg", "s0"),
            ("arrow", "L2", ONE_HOUR, AWAY, "s2"),
            ("seg", "s1"),
        )
        cov = coverage(run_policy_pass(ev))
        assert policy_key(meter) in cov["s1"]
        assert policy_key(NO_PARKING) not in cov["s1"]

    @pytest.mark.parametrize("two_hour_first", [True, False])
    def test_poles_on_one_boundary_act_as_one_split_pole(
        self, two_hour_first: bool
    ) -> None:
        # Two poles on the same segment boundary: "<- 2 hr" on one, "no
        # parking ->" on the other. Their order in the location list is
        # arbitrary; either way 2-hr covers the segment before the boundary
        # and no parking the segment after it.
        poles = [
            ("arrow", "L2", TWO_HOUR, TOWARD, "s2"),
            ("arrow", "L3", NO_PARKING, AWAY, "s3"),
        ]
        ev = events(
            ("arrow", "L1", NO_PARKING, TOWARD, "s1"),
            ("seg", "before"),
            *(poles if two_hour_first else poles[::-1]),
            ("seg", "after"),
        )
        fwd = coverage(run_policy_pass(ev))
        assert fwd == {"after": [policy_key(NO_PARKING)]}
        rev = ev.iloc[::-1].reset_index(drop=True)
        rev["direction"] = rev["direction"].replace({TOWARD: AWAY, AWAY: TOWARD})
        assert coverage(run_policy_pass(rev)) == {"before": [policy_key(TWO_HOUR)]}


class TestResolvePasses:
    def test_explicit_arrow_beats_no_arrow_sign_downstream(self) -> None:
        # No stopping -> then a 2-hr sign without an arrow: between them the
        # forward pass brings no stopping and the backward pass 2-hr.
        ev = events(
            ("seg", "before"),
            ("arrow", "L1", NO_STOPPING, AWAY, "s1"),
            ("seg", "between"),
            no_arrow("L2", TWO_HOUR, "s2"),
            ("seg", "after"),
        )
        cov = resolved(ev)
        assert cov["between"] == [policy_key(NO_STOPPING)]
        assert cov["after"] == [policy_key(TWO_HOUR)]
        assert "before" not in cov

    def test_explicit_arrow_beats_no_arrow_sign_upstream(self) -> None:
        # 2-hr without an arrow, then <- no stopping: the explicit arrow wins
        # even though the 2-hr sign comes first in traffic order.
        ev = events(
            ("seg", "before"),
            no_arrow("L1", TWO_HOUR, "s1"),
            ("seg", "between"),
            ("arrow", "L2", NO_STOPPING, TOWARD, "s2"),
            ("seg", "after"),
        )
        cov = resolved(ev)
        assert cov["between"] == [policy_key(NO_STOPPING)]
        assert cov["before"] == [policy_key(TWO_HOUR)]

    def test_traffic_order_breaks_ties_between_explicit_arrows(self) -> None:
        ev = events(
            ("arrow", "L1", NO_PARKING, AWAY, "s1"),
            ("seg", "between"),
            ("arrow", "L2", TWO_HOUR, TOWARD, "s2"),
        )
        assert resolved(ev)["between"] == [policy_key(NO_PARKING)]

    def test_traffic_order_breaks_ties_between_no_arrow_signs(self) -> None:
        ev = events(
            no_arrow("L1", TWO_HOUR, "s1"),
            ("seg", "between"),
            no_arrow("L2", NO_PARKING, "s2"),
        )
        assert resolved(ev)["between"] == [policy_key(TWO_HOUR)]

    def test_stricter_wins_at_the_same_pole(self) -> None:
        ev = events(
            ("arrow", "L1", TWO_HOUR, AWAY, "s1"),
            ("arrow", "L1", NO_STOPPING, AWAY, "s2"),
            ("seg", "s0"),
        )
        assert resolved(ev)["s0"] == [policy_key(NO_STOPPING)]

    def test_same_sign_policies_coexist(self) -> None:
        ev = events(
            ("arrow", "L1", RES_ONLY, AWAY, "s1"),
            ("arrow", "L1", TWO_HOUR_EXCEPT_RES, AWAY, "s1"),
            ("seg", "s0"),
        )
        assert len(resolved(ev)["s0"]) == 2

    def test_sign_beats_meter(self) -> None:
        meter = TWO_HOUR | {"rules": [{"activity": "parking", "rate": {"rate": 200}}]}
        ev = events(
            ("arrow", "L1", meter, AWAY, "m1", True),
            ("seg", "metered"),
            ("arrow", "L2", NO_PARKING, AWAY, "s1"),
            ("seg", "both"),
            ("arrow", "L3", meter, TOWARD, "m1", True),
        )
        cov = resolved(ev)
        assert cov["metered"] == [policy_key(meter)]
        assert cov["both"] == [policy_key(NO_PARKING)]

    def test_meter_beats_parking_allowance(self) -> None:
        # A time-limit plate restating the meter: the meter keeps its rate.
        meter = TWO_HOUR | {"rules": [{"activity": "parking", "rate": {"rate": 200}}]}
        ev = events(
            ("arrow", "L1", meter, AWAY, "m1", True),
            ("seg", "metered"),
            ("arrow", "L2", TWO_HOUR, AWAY, "s1"),
            ("seg", "both"),
            ("arrow", "L3", meter, TOWARD, "m1", True),
            ("seg", "after"),
        )
        cov = resolved(ev)
        assert cov["both"] == [policy_key(meter)]
        assert cov["after"] == [policy_key(TWO_HOUR)]

    def test_user_specific_parking_beats_meter(self) -> None:
        meter = TWO_HOUR | {"rules": [{"activity": "parking", "rate": {"rate": 200}}]}
        accessible = {
            "rules": [{"activity": "parking", "user_classes": ["accessible"]}],
            "priority": 60,
        }
        ev = events(
            ("arrow", "L1", meter, AWAY, "m1", True),
            ("arrow", "L1", accessible, AWAY, "s1"),
            ("seg", "both"),
            ("arrow", "L2", meter, TOWARD, "m1", True),
        )
        assert resolved(ev)["both"] == [policy_key(accessible)]

    def test_overlays_are_kept(self) -> None:
        ev = events(
            ("arrow", "L1", TWO_HOUR, AWAY, "s1"),
            ("seg", "s0"),
            no_arrow("L2", STREET_CLEANING, "s2"),
            ("seg", "s1"),
        )
        cov = resolved(ev)
        assert cov["s0"] == sorted([policy_key(TWO_HOUR), policy_key(STREET_CLEANING)])


def sign(policy: dict, arrow: str, sign_id: str) -> LocationPolicy:
    return LocationPolicy(policy, policy_key(policy), arrow, sign_id, False)


class TestBlockface:
    def test_two_directions_on_one_sign_are_not_a_bundle(self) -> None:
        # "No parking ->" (right: toward the segment before) at A, then one
        # sign at B with "<- 2 hr" toward the segment before and "no parking
        # ->" away from it. 2-hr covers only the segment between A and B: the
        # no parking arrow at A stops it, although sign B also carries no
        # parking (in the other direction).
        index = {
            "A": [sign(NO_PARKING, "right", "sA")],
            "B": [sign(TWO_HOUR, "right", "sB"), sign(NO_PARKING, "left", "sB")],
        }
        block = pd.DataFrame(
            {
                "segment_id": ["s0", "s1", "s2"],
                "segment_seq": [0, 1, 2],
                "is_left_side_oneway": [False] * 3,
                "upstream_loc_list": [None, ["A"], ["B"]],
                "downstream_loc_list": [["A"], ["B"], None],
            }
        )
        out = {
            r["segment_id"]: [policy_key(p) for p in r["policy_list"]]
            for r in process_single_blockface(block, index, {})
        }
        assert out == {
            "s0": [policy_key(NO_PARKING)],
            "s1": [policy_key(TWO_HOUR)],
            "s2": [policy_key(NO_PARKING)],
        }
