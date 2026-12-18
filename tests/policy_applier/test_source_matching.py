"""Rule equality is narrow; directional propagation retains source evidence."""

from copy import deepcopy

import geopandas as gpd
import pandas as pd
import pytest
from policy_applier.core import process_single_blockface
from policy_applier.handler_utils.handler import (
    Direction,
    policy_comparison_key,
    run_policy_pass,
)
from shapely.geometry import LineString, Point

from smart_prototype.boston_refresh.reconcile import compose_interval


def regulation(source: str = "a") -> dict:
    return {
        "policy_id": source,
        "priority": 38,
        "rules": [{"activity": "no parking"}],
        "time_spans": [{"days_of_week": ["mon", "tue"]}],
    }


def pass_events(rows: list[tuple], reverse: bool = False) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=["type", "id", "policy", "direction"])
    if reverse:
        frame = frame.iloc[::-1].copy()
        frame["direction"] = frame["direction"].replace(
            {Direction.AWAY: Direction.TOWARD, Direction.TOWARD: Direction.AWAY}
        )
    return run_policy_pass(frame)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("ids", [("a", "b"), (None, "b"), ("missing", None)])
def test_termination_in_both_directions(reverse: bool, ids: tuple) -> None:
    a, b = regulation(), regulation()
    for policy, value in zip((a, b), ids, strict=True):
        if value == "missing":
            policy.pop("policy_id")
        else:
            policy["policy_id"] = value
    b = dict(reversed(list(b.items())))
    b["rules"] = [dict(reversed(list(r.items()))) for r in b["rules"]]
    frozen = deepcopy([a, b])
    result = pass_events(
        [
            ("segment", "before", None, None),
            ("arrow", "start", a, Direction.AWAY),
            ("segment", "between", None, None),
            ("arrow", "end", b, Direction.TOWARD),
            ("segment", "after", None, None),
        ],
        reverse,
    )
    assert result["segment"].tolist() == ["between"]
    assert result.iloc[0]["policy"] == (b if reverse else a)
    assert [a, b] == frozen


@pytest.mark.parametrize(
    "field,value",
    [
        ("priority", 39),
        ("time_spans", [{"days_of_week": ["tue", "mon"]}]),
        ("time_spans", [{"days_of_week": ["wed"]}]),
        ("rules", [{"activity": "no parking", "users": ["permit"]}]),
        ("metadata", {"policy_id": "nested-is-significant"}),
        ("name", "different name"),
        ("metadata", None),
        ("rules", [{"activity": "parking"}, {"activity": "no parking"}]),
    ],
)
def test_only_top_level_id_is_ignored(field: str, value: object) -> None:
    a, b = regulation(), regulation("b")
    b[field] = value
    assert policy_comparison_key(a) != policy_comparison_key(b)
    result = pass_events(
        [
            ("arrow", "start", a, Direction.AWAY),
            ("arrow", "end", b, Direction.TOWARD),
            ("segment", "after", None, None),
        ]
    )
    assert result["policy"].tolist() == [a]


def test_nested_object_order_but_not_nested_ids_or_rule_order() -> None:
    a = {
        "policy_id": "a",
        "rules": [{"activity": "parking", "metadata": {"b": 2, "a": 1}}],
    }
    b = {
        "rules": [{"metadata": {"a": 1, "b": 2}, "activity": "parking"}],
        "policy_id": "b",
    }
    assert policy_comparison_key(a) == policy_comparison_key(b)
    a["rules"][0]["policy_id"] = "nested-a"
    b["rules"][0]["policy_id"] = "nested-b"
    assert policy_comparison_key(a) != policy_comparison_key(b)
    assert policy_comparison_key({"rules": [a, b]}) != policy_comparison_key(
        {"rules": [b, a]}
    )


def test_repeated_starts_keep_sources_and_stop_as_one_group() -> None:
    a, b, c = (regulation(k) for k in "abc")
    result = pass_events(
        [
            ("arrow", "one", a, Direction.AWAY),
            ("segment", "first", None, None),
            ("arrow", "two", b, Direction.AWAY),
            ("arrow", "repeat", a, Direction.AWAY),
            ("segment", "second", None, None),
            ("arrow", "end", c, Direction.TOWARD),
            ("segment", "after", None, None),
        ]
    )
    assert result.groupby("segment")["policy"].apply(list).to_dict() == {
        "first": [a],
        "second": [a, b],
    }
    result.iloc[0]["policy"]["rules"][0]["activity"] = "changed by consumer"
    assert a["rules"][0]["activity"] == "no parking"
    assert result.iloc[1]["policy"]["rules"][0]["activity"] == "no parking"


@pytest.mark.parametrize("final_direction", [Direction.TOWARD, Direction.AWAY])
def test_boundary_keeps_arrow_order(final_direction: Direction) -> None:
    a, b = regulation(), regulation("b")
    result = pass_events(
        [
            ("arrow", "boundary", a, Direction.AWAY),
            ("arrow", "boundary", b, final_direction),
            ("segment", "after", None, None),
        ]
    )
    assert result["policy"].tolist() == (
        [a, b] if final_direction == Direction.AWAY else []
    )


def block_result(policies: list[tuple], left_side: bool = False) -> list[dict]:
    points = [Point(-71.06 + i * 0.0001, 42.35) for i in range(4)]
    rows = [
        {
            "segment_id": name,
            "segment_seq": i,
            "blockface_id": "face",
            "is_left_side_oneway": left_side,
            "upstream_loc_list": None if i == 0 else [f"loc{i}"],
            "downstream_loc_list": None if i == 2 else [f"loc{i + 1}"],
            "geography": LineString([points[i], points[i + 1]]),
        }
        for i, name in enumerate(("before", "between", "after"))
    ]
    block = gpd.GeoDataFrame(rows, geometry="geography", crs=4326)
    locations = pd.DataFrame(
        [
            {"asset_location_id": loc, "policy_json": policy, "policy_arrow": arrow}
            for loc, policy, arrow in policies
        ]
    )
    geometries = pd.DataFrame(
        [{"id": r["segment_id"], "geometry": r["geography"]} for r in rows]
        + [{"id": f"loc{i}", "geometry": points[i]} for i in (1, 2)]
    )
    return process_single_blockface(block, locations, geometries, {})


@pytest.mark.parametrize("left_side", [False, True])
def test_endpoint_sources_survive_composition(left_side: bool) -> None:
    a, b = regulation(), regulation("b")
    start, end = ("right", "left") if left_side else ("left", "right")
    result = block_result([("loc1", a, start), ("loc2", b, end)], left_side)
    assert [r["segment_id"] for r in result] == ["before", "between", "after"]
    assert result[0]["policy_list"] == result[2]["policy_list"] == []
    propagated = result[1]["policy_list"]
    assert {p["policy_id"] for p in propagated} == {"a", "b"}
    policies, audit = compose_interval(
        propagated, {k: {"reliability": 2, "completeness": 10} for k in ("a", "b")}
    )
    assert len(policies) == 1
    assert audit[0]["source_candidates"] == ["a", "b"]


@pytest.mark.parametrize("arrow", [None, "both"])
@pytest.mark.parametrize("left_side", [False, True])
def test_equivalent_shared_boundary_sources(arrow: str | None, left_side: bool) -> None:
    result = block_result(
        [("loc1", regulation(), arrow), ("loc1", regulation("b"), arrow)], left_side
    )
    for row in result:
        assert {p["policy_id"] for p in row["policy_list"]} == {"a", "b"}
        assert len(row["policy_list"]) == 2


def test_missing_and_null_ids_remain_distinct_payloads() -> None:
    missing, null = regulation(), regulation()
    missing.pop("policy_id")
    null["policy_id"] = None
    result = block_result([("loc1", missing, "left"), ("loc2", null, "right")])
    assert result[0]["policy_list"] == result[2]["policy_list"] == []
    assert missing in result[1]["policy_list"] and null in result[1]["policy_list"]
    assert len(result[1]["policy_list"]) == 2
