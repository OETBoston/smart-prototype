import json
import math
from collections.abc import Hashable, Mapping
from typing import Any

import geopandas as gpd
import pandas as pd
from curb_utils.logging import get_logger
from dotenv import load_dotenv
from rich.progress import track

from policy_applier.config import PolicyApplierConfig
from policy_applier.db_utils import (
    append_curb_segment_policies,
    append_policy_handling_jobs,
    read_policy_applier_tables,
)
from policy_applier.handler_utils import (
    PARKING_ANYTIME_POLICY,
    Direction,
)
from policy_applier.handler_utils.collision import policy_key
from policy_applier.handler_utils.handler import (
    LocationPolicy,
    build_events,
    build_location_index,
    reverse_events,
    run_pass,
    source_bundles,
)
from policy_applier.handler_utils.resolution import resolve_pass_rows

# Session settings
load_dotenv()
logger = get_logger(__name__)


def prepare_location_policies(
    df_segments: gpd.GeoDataFrame,
    df_signs: pd.DataFrame,
    df_asset_locations: gpd.GeoDataFrame,
    df_sign_policies: pd.DataFrame,
    df_meter_policies: pd.DataFrame,
    df_nonsign_features: pd.DataFrame,
) -> tuple[pd.DataFrame, dict]:
    """Prepare location-policy dataframe by joining signs/meters with their
    policies and creating a unified policy lookup.
    Also prepares the non-sign feature lookup.

    Returns:
    - df_location_policies: DataFrame with asset_location_id, location,
        policy_id, policy_json, policy_arrow, source_id (the sign or meter
        policy that emitted the policy; policies of one source form a bundle),
        fixed_extent (True for meters)
    - feature_lookup: Dict mapping feature_location to feature_type for
        non-sign features
    """
    # Non-sign features lookup (e.g. fire hydrants, bus stops)
    feature_lookup = df_nonsign_features.set_index("feature_location")[
        "feature_type"
    ].to_dict()

    # Join sign and policy information
    df_location_signs = pd.merge(
        df_asset_locations,
        df_signs,
        left_on="asset_location_id",
        right_on="sign_location_id",
        how="inner",
    )
    df_location_sign_policies = pd.merge(
        df_location_signs, df_sign_policies, on="sign_id", how="left"
    )
    df_location_sign_policies = df_location_sign_policies[
        [
            "asset_location_id",
            "location",
            "sign_policy_id",
            "policy_json",
            "policy_arrow",
            "sign_id",
        ]
    ].rename(columns={"sign_id": "source_id"})
    df_location_sign_policies["fixed_extent"] = False

    # Join meter and meter policy information
    df_location_meter_policies_start = pd.merge(
        df_asset_locations[["asset_location_id", "location"]],
        df_meter_policies[
            ["start_asset_location_id", "meter_policy_id", "policy_json"]
        ],
        left_on="asset_location_id",
        right_on="start_asset_location_id",
        how="inner",
    )
    df_location_meter_policies_start["policy_arrow"] = Direction.AWAY

    df_location_meter_policies_end = pd.merge(
        df_asset_locations[["asset_location_id", "location"]],
        df_meter_policies[["end_asset_location_id", "meter_policy_id", "policy_json"]],
        left_on="asset_location_id",
        right_on="end_asset_location_id",
        how="inner",
    )
    df_location_meter_policies_end["policy_arrow"] = Direction.TOWARD

    df_location_meter_policies = pd.concat(
        [df_location_meter_policies_start, df_location_meter_policies_end],
        ignore_index=True,
    )
    df_location_meter_policies["source_id"] = df_location_meter_policies[
        "meter_policy_id"
    ]
    # Meter zones are given by their start and end locations, not inferred
    # from arrows, so collisions never stop them.
    df_location_meter_policies["fixed_extent"] = True
    df_location_meter_policies = df_location_meter_policies[
        [
            "asset_location_id",
            "location",
            "meter_policy_id",
            "policy_json",
            "policy_arrow",
            "source_id",
            "fixed_extent",
        ]
    ]

    # Combine sign and meter policies into a unified location-policy dataframe
    df_location_policies = pd.concat(
        [
            df_location_sign_policies.rename(columns={"sign_policy_id": "policy_id"}),
            df_location_meter_policies.rename(columns={"meter_policy_id": "policy_id"}),
        ],
        ignore_index=True,
    )
    return df_location_policies, feature_lookup


def validate_blockface(df_block: gpd.GeoDataFrame, blockface_id: str) -> None:
    """Validate blockface consistency before processing.

    Raises:
        ValueError: If blockface has mixed one-way side values or
            broken sequence.
    """
    # Check for mixed one-way side values
    if df_block["is_left_side_oneway"].nunique() > 1:
        raise ValueError(
            f"Blockface {blockface_id} contains mixed one-way side values!"
        )

    # Assert 'segment_seq' is a perfect 0 to n-1 sequence
    expected_seq = pd.Series(range(len(df_block)), dtype=df_block["segment_seq"].dtype)
    if not df_block["segment_seq"].equals(expected_seq):
        raise ValueError(
            f"Sequence for {blockface_id} is broken or doesn't start at 0!"
        )


SEGMENT_COLUMNS = [
    "segment_id",
    "blockface_id",
    "segment_seq",
    "is_left_side_oneway",
    "upstream_loc_list",
    "downstream_loc_list",
]


def process_single_blockface(
    df_block: pd.DataFrame,
    df_location_policies: "pd.DataFrame | Mapping[Any, list[LocationPolicy]]",
    feature_lookup: dict,
    stop_on_collision: bool = True,
) -> list[dict]:
    """Process a single blockface through forward/backward passes and
        return policies.

    With `stop_on_collision`, an active policy stops at the first sign of a
    colliding policy (see `handler_utils.collision`), and policies arriving
    from opposite directions are resolved so that no segment keeps a colliding
    pair (see `handler_utils.resolution`).

    Args:
        df_block: Segments of one blockface, ordered by segment_seq.
        df_location_policies: From `prepare_location_policies`, or its
            `build_location_index` (much faster when processing many blocks).
        feature_lookup: Non-sign feature type per asset location.
        stop_on_collision: Stop and resolve colliding policies.

    Returns:
        list: List of dicts with segment_id and policy_list for each segment.
    """
    index = (
        build_location_index(df_location_policies)
        if isinstance(df_location_policies, pd.DataFrame)
        else df_location_policies
    )
    return _process_block_rows(
        df_block.to_dict("records"), index, feature_lookup, stop_on_collision
    )


def _priority_sort_key(priority: object) -> tuple[bool, float]:
    missing = priority is None or (isinstance(priority, float) and math.isnan(priority))
    return (missing, 0.0 if missing else float(priority))


def _process_block_rows(
    rows: list[dict],
    location_index: Mapping[Any, list[LocationPolicy]],
    feature_lookup: Mapping[Hashable, str],
    stop_on_collision: bool,
) -> list[dict]:
    """`process_single_blockface` on segment row dicts ordered by segment_seq."""
    # 1. Generate Log
    events = build_events(
        rows, location_index, bool(rows[0]["is_left_side_oneway"]), feature_lookup
    )
    bundles = source_bundles(events) if stop_on_collision else {}

    # 2. Forward and backward passes
    fwd = run_pass(events, stop_on_collision, bundles)
    bwd = run_pass(reverse_events(events), stop_on_collision, bundles)

    # 3. Merge the passes
    segment_order = [row["segment_id"] for row in rows]
    if stop_on_collision:
        # Policies arriving from both directions may meet: resolve by arrow
        # explicitness, then traffic order (see handler_utils.resolution).
        merged = resolve_pass_rows(fwd, bwd, segment_order, bundles)
    else:
        merged = [r for r in fwd + bwd if r["policy"] is not None]

    if not merged:
        return []

    # 4. Same regulation read from different signs counts once (keeping its
    # strictest priority); then order each segment's policies by priority.
    best: dict[Hashable, dict[str, tuple]] = {seg: {} for seg in segment_order}
    for i, row in enumerate(merged):
        policy = row["policy"]
        key = row.get("key") or policy_key(policy)
        rank = (_priority_sort_key(row["priority"]), i)
        current = best[row["segment"]].get(key)
        if current is None or rank < current[0]:
            best[row["segment"]][key] = (rank, policy, row["priority"])

    results = []
    for seg in segment_order:
        entries = sorted(
            (_priority_sort_key(priority), key, policy)
            for key, (_, policy, priority) in best[seg].items()
        )
        results.append(
            {"segment_id": seg, "policy_list": [policy for _, _, policy in entries]}
        )
    return results


def _check_block(blockface: Hashable, rows: list[dict]) -> None:
    """Same checks as `validate_blockface`, on row dicts."""
    if len({bool(r["is_left_side_oneway"]) for r in rows}) > 1:
        raise ValueError(f"Blockface {blockface} contains mixed one-way side values!")
    if [r["segment_seq"] for r in rows] != list(range(len(rows))):
        raise ValueError(f"Sequence for {blockface} is broken or doesn't start at 0!")


def _process_block(
    blockface: Hashable,
    rows: list[dict],
    location_index: Mapping[Any, list[LocationPolicy]],
    feature_lookup: Mapping[Hashable, str],
    stop_on_collision: bool,
) -> list[dict]:
    # Handle empty blockfaces
    if (
        len(rows) == 1
        and rows[0]["upstream_loc_list"] is None
        and rows[0]["downstream_loc_list"] is None
    ):
        return [{"segment_id": rows[0]["segment_id"], "policy_list": []}]
    # TODO: acceptable continue processing other blockfaces if one fails?
    try:
        return _process_block_rows(
            rows, location_index, feature_lookup, stop_on_collision
        )
    except Exception as e:
        logger.exception(f"Error processing blockface {blockface}: {e}")
        return []


def process_segment_policies(
    df_segments: gpd.GeoDataFrame,
    df_signs: pd.DataFrame,
    df_asset_locations: gpd.GeoDataFrame,
    df_sign_policies: pd.DataFrame,
    df_meter_policies: pd.DataFrame,
    df_nonsign_features: pd.DataFrame,
    default_parking_anytime: bool = False,
    stop_on_collision: bool = True,
) -> pd.DataFrame | None:
    """Process all blockfaces to determine curb policies.

    Returns:
        pd.DataFrame: DataFrame with segment_id and policy_list columns,
            or None if no results.
    """
    df_location_policies, feature_lookup = prepare_location_policies(
        df_segments,
        df_signs,
        df_asset_locations,
        df_sign_policies,
        df_meter_policies,
        df_nonsign_features,
    )
    location_index = build_location_index(df_location_policies)

    # Segments grouped by blockface (in order of first appearance), each
    # ordered by segment_seq
    blocks: dict[Hashable, list[dict]] = {}
    for row in pd.DataFrame(df_segments[SEGMENT_COLUMNS]).to_dict("records"):
        blocks.setdefault(row["blockface_id"], []).append(row)
    for blockface, rows in blocks.items():
        rows.sort(key=lambda r: r["segment_seq"])
        _check_block(blockface, rows)

    all_blockface_results: list[dict] = []
    for blockface, rows in track(blocks.items(), description="processing blockfaces"):
        all_blockface_results.extend(
            _process_block(
                blockface, rows, location_index, feature_lookup, stop_on_collision
            )
        )

    # Format Final Output
    if all_blockface_results:
        df_final = pd.DataFrame(all_blockface_results)

        # if true, will output a default "Parking Anytime" policy at low priority
        # on all segments. can be used to ensure that parking is allowed at a
        # a given time when no other policies are active (e.g. overnight)
        if default_parking_anytime:
            df_final["policy_list"] = df_final["policy_list"].apply(
                lambda x: x + [PARKING_ANYTIME_POLICY]
            )
        df_final["policy_list"] = df_final["policy_list"].apply(json.dumps)
        return df_final

    # TODO: Possibly raise an error instead?
    return None


def policy_applier(config: PolicyApplierConfig) -> None:
    """Main execution block to fetch, process, and propagate curb policies.

    Args:
        config (PolicyApplierConfig): Configuration for the policy applier.
    """
    logger.info("Starting policy applier.")

    # Autodetction of job ids must be upstream
    for job_name, job_id in config.source_jobs:
        if job_id == "auto":
            raise RuntimeError(
                f"Failed to resolve auto-detection of job id for {job_name}"
            )

    curb_segmenter_job_id = config.source_jobs.curb_segmenter
    sign_reader_job_id = config.source_jobs.sign_reader
    # satify type checker. actual case handled above.
    assert curb_segmenter_job_id != "auto"
    assert sign_reader_job_id != "auto"

    # Data Ingestion
    (
        df_segments,
        df_signs,
        df_asset_locations,
        df_sign_policies,
        df_meter_policies,
        df_nonsign_features,
    ) = read_policy_applier_tables(
        curb_segment_job_id=curb_segmenter_job_id,
        sign_reader_job_id=sign_reader_job_id,
        db_name=config.db_name,
        db_schema=config.db_schema,
    )

    # Process policies
    df_final = process_segment_policies(
        df_segments=df_segments,
        df_signs=df_signs,
        df_asset_locations=df_asset_locations,
        df_sign_policies=df_sign_policies,
        df_meter_policies=df_meter_policies,
        df_nonsign_features=df_nonsign_features,
        default_parking_anytime=config.default_parking_anytime,
        stop_on_collision=config.stop_on_collision,
    )

    # Write to database
    # TODO: df_final should not be None.
    if df_final is not None:
        # Optionally, write to csv file for debugging purposes
        if config.write_to_csv:
            csv_file_path = config.csv_file_path or "curb_policy_output.csv"
            df_final.to_csv(csv_file_path, index=False)
        new_job_id = append_policy_handling_jobs(
            db_name=config.db_name,
            db_schema=config.db_schema,
            job_name=config.job_name,
            job_description=config.job_description,
        )
        append_curb_segment_policies(
            df_final,
            job_id=new_job_id,
            db_name=config.db_name,
            db_schema=config.db_schema,
        )
    logger.info("Policy applier finished.")
