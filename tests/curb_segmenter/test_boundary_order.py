"""Tiny-segment merging must preserve the physical order of endpoint events."""

import numpy as np
import pandas as pd
import pytest
from curb_segmenter.curb_segmentation import _aggregate_location_list
from policy_applier.handler_utils.handler import Direction, run_policy_pass


@pytest.mark.parametrize(
    ("tiny", "position", "expected"),
    [
        ([False, True, True], "downstream_location", ["start", "end"]),
        ([True, True, False], "upstream_location", ["outer", "start", "end"]),
    ],
)
def test_collapsed_endpoints_follow_physical_order(
    tiny: list[bool], position: str, expected: list[str]
) -> None:
    group = pd.DataFrame(
        {
            "upstream_location": ["outer", "start", "end"],
            "downstream_location": ["start", "end", "end"],
        }
    )
    assert (
        _aggregate_location_list(group, np.array(tiny), True, True, position)
        == expected
    )


@pytest.mark.parametrize("order", [("z", "a"), ("a", "z")])
def test_missing_anchor_preserves_first_seen_order(order: tuple[str, str]) -> None:
    # The same two anchors can occur in either direction along a curb.
    first, last = order
    group = pd.DataFrame(
        {
            "upstream_location": [None] * 4,
            "downstream_location": [first, None, last, first],
        }
    )
    assert _aggregate_location_list(
        group, np.array([False, True, True, True]), True, True, "downstream_location"
    ) == list(order)


@pytest.mark.parametrize("reverse", [False, True])
def test_collapsed_meter_span_does_not_cover_neighboring_intervals(
    reverse: bool,
) -> None:
    policy = {"policy_id": "meter", "rules": [{"activity": "parking"}]}
    frame = pd.DataFrame(
        [
            ("segment", "before", None, None),
            ("arrow", "start", policy, Direction.AWAY),
            ("arrow", "end", policy, Direction.TOWARD),
            ("segment", "after", None, None),
        ],
        columns=["type", "id", "policy", "direction"],
    )
    if reverse:
        frame = frame.iloc[::-1].reset_index(drop=True)
        frame["direction"] = frame.direction.replace(
            {Direction.AWAY: Direction.TOWARD, Direction.TOWARD: Direction.AWAY}
        )
    assert run_policy_pass(frame).empty
