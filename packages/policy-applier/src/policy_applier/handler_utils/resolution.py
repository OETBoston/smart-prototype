"""Resolve collisions between the forward and the backward pass.

Each pass on its own is collision-free (see `run_policy_pass`), but their union
is not: a policy coming from upstream and a policy coming from downstream can
meet on the same segments. Such meetings are resolved by run (one opening of a
policy within a pass), from the strongest to the weakest class:

1. forward pass, explicit arrow
2. backward pass, explicit arrow
3. forward pass, inferred arrow (sign without an arrow)
4. backward pass, inferred arrow

So an explicit arrow beats a sign without an arrow, and between equals the sign
met first in the direction of traffic wins. A run walks its segments in its own
pass direction and stops at the first segment where a stronger colliding policy
is already accepted; it does not reappear beyond that point.

Meters have a fixed extent and are not cut; they are resolved per segment:

- against a general parking allowance from a sign (see
  `collision.is_parking_allowance`, typically the meter's time-limit plate),
  the meter wins, as it carries the rate: the sign policy is dropped on the
  metered segments only;
- against any other sign policy (prohibitions, loading, user-specific
  parking), the sign wins and the meter is dropped on that segment;
- between colliding meters, the stricter one (lower CDS priority) wins.

Policies read from the same sign (or restated by it) never collide with each
other, nor do overlays (see `collision.keys_collide`).
"""

from collections import defaultdict
from collections.abc import Hashable, Mapping
from typing import Any

import pandas as pd
from curb_utils.logging import get_logger

from .collision import is_parking_allowance
from .handler import are_companions, collide, policy_priority

logger = get_logger(__name__)

RESOLVED_COLUMNS = ["segment", "policy", "priority"]


# Run classes, strongest first (see the module docstring)
_RANK_NAMES = [
    "forward explicit",
    "backward explicit",
    "forward inferred",
    "backward inferred",
    "meter",
]
_METER_RANK = 4


def _conflict(
    key: str, source: object, accepted: list[tuple[str, Any, int]], bundles: Mapping
) -> tuple[str, Any, int] | None:
    for acc_key, acc_source, acc_rank in accepted:
        if collide(key, acc_key) and not are_companions(
            key, source, acc_key, acc_source, bundles
        ):
            return acc_key, acc_source, acc_rank
    return None


def _conflicts(
    key: str, source: object, accepted: list[tuple[str, Any, int]], bundles: Mapping
) -> list[int]:
    """Positions in `accepted` of the entries colliding with `key`."""
    return [
        i
        for i, (acc_key, acc_source, _) in enumerate(accepted)
        if collide(key, acc_key)
        and not are_companions(key, source, acc_key, acc_source, bundles)
    ]


def resolution_rule(loser_rank: int, winner_rank: int) -> str:
    """Name of the rule that settled a cross-pass collision (for diagnostics)."""
    if winner_rank == _METER_RANK and loser_rank != _METER_RANK:
        return "meter wins over parking allowance"
    if loser_rank == _METER_RANK:
        return "sign wins" if winner_rank != _METER_RANK else "stricter meter"
    if (loser_rank >= 2) != (winner_rank >= 2):
        return "explicit arrow wins"
    return "traffic order"


def resolve_passes(
    df_fwd: pd.DataFrame,
    df_bwd: pd.DataFrame,
    segment_order: list[Hashable],
    bundles: Mapping[Any, set[str]],
) -> pd.DataFrame:
    """Merge the two passes into collision-free segment policies.

    Args:
        df_fwd: Output of `run_policy_pass` in traffic order.
        df_bwd: Output of `run_policy_pass` on the reversed event log.
        segment_order: Segment ids in traffic order (forward pass order).
        bundles: Policy keys emitted by each source (`source_bundles`).

    Returns:
        pd.DataFrame: Columns ['segment', 'policy', 'priority'], one row per
            accepted (segment, policy); equivalent policies may repeat.
    """
    rows = resolve_pass_rows(
        df_fwd.to_dict("records"),
        df_bwd.to_dict("records"),
        segment_order,
        bundles,
    )
    return pd.DataFrame(rows, columns=RESOLVED_COLUMNS)


def resolve_pass_rows(
    fwd_rows: list[dict],
    bwd_rows: list[dict],
    segment_order: list[Hashable],
    bundles: Mapping[Any, set[str]],
) -> list[dict]:
    """`resolve_passes` on the row dicts of `run_pass`; rows also keep 'key'."""
    position = {seg: i for i, seg in enumerate(segment_order)}
    accepted: dict[Hashable, list[tuple[str, Any, int]]] = defaultdict(list)

    runs = []
    meters: list[dict] = []
    for forward, rows in ((True, fwd_rows), (False, bwd_rows)):
        by_run: dict[int, list[dict]] = defaultdict(list)
        for row in rows:
            if row["policy"] is None:
                continue
            if row["fixed_extent"]:
                meters.append(row)
            else:
                by_run[row["run"]].append(row)
        for run, run_rows in by_run.items():
            rank = (0 if run_rows[0]["explicit"] else 2) + (0 if forward else 1)
            run_rows.sort(key=lambda r: position[r["segment"]], reverse=not forward)
            runs.append((rank, run, run_rows))

    # Accepted (key, source, rank) per segment, with the output row alongside
    rows_of: dict[Hashable, list[dict]] = defaultdict(list)
    for rank, _, run_rows in sorted(runs, key=lambda r: (r[0], r[1])):
        for row in run_rows:
            seg = row["segment"]
            hit = _conflict(row["key"], row["source"], accepted[seg], bundles)
            if hit is not None:
                logger.debug(
                    f"Cut {_RANK_NAMES[rank]} {row['key']} at segment {seg}: "
                    f"{resolution_rule(rank, hit[2])} ({_RANK_NAMES[hit[2]]} {hit[0]})"
                )
                break
            accepted[seg].append((row["key"], row["source"], rank))
            rows_of[seg].append(row)

    seen = set()
    unique_meters = []
    for row in meters:
        if (row["segment"], row["key"]) not in seen:
            seen.add((row["segment"], row["key"]))
            unique_meters.append(row)
    unique_meters.sort(key=lambda r: (policy_priority(r["policy"]), r["key"]))
    for row in unique_meters:
        seg = row["segment"]
        hits = _conflicts(row["key"], row["source"], accepted[seg], bundles)
        winner = next(
            (
                i
                for i in hits
                if accepted[seg][i][2] == _METER_RANK
                or not is_parking_allowance(rows_of[seg][i]["policy"])
            ),
            None,
        )
        if winner is not None:
            acc_key, _, acc_rank = accepted[seg][winner]
            logger.debug(
                f"Dropped meter {row['key']} on segment {seg}: "
                f"{resolution_rule(_METER_RANK, acc_rank)} ({acc_key})"
            )
            continue
        for i in sorted(hits, reverse=True):
            logger.debug(
                f"Dropped {_RANK_NAMES[accepted[seg][i][2]]} {accepted[seg][i][0]} "
                f"on segment {seg}: "
                f"{resolution_rule(accepted[seg][i][2], _METER_RANK)} ({row['key']})"
            )
            del accepted[seg][i]
            del rows_of[seg][i]
        accepted[seg].append((row["key"], row["source"], _METER_RANK))
        rows_of[seg].append(row)

    return [
        {
            "segment": seg,
            "policy": row["policy"],
            "priority": row["priority"],
            "key": row["key"],
        }
        for seg, seg_rows in rows_of.items()
        for row in seg_rows
    ]
