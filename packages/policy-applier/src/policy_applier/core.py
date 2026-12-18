import json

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
    generate_event_log,
    run_policy_pass,
)
from policy_applier.handler_utils.handler import policy_comparison_key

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
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Prepare location-policy dataframe by joining signs/meters with their
    policies and creating a unified policy lookup.
    Also prepares geometry lookup and non-sign feature lookup.

    Returns:
    - df_location_policies: DataFrame with asset_location_id, location,
        policy_id, policy_json, policy_arrow
    - df_geom: DataFrame with id and geometry for segments and asset locations
    - feature_lookup: Dict mapping feature_location to feature_type for
        non-sign features
    """
    # Non-sign features lookup (e.g. fire hydrants, bus stops)
    feature_lookup = df_nonsign_features.set_index("feature_location")[
        "feature_type"
    ].to_dict()

    # Prepare Geometry Lookup
    df_geom = pd.concat(
        [
            df_segments[["segment_id", "geography"]].rename(
                columns={"segment_id": "id", "geography": "geometry"}
            ),
            df_asset_locations[["asset_location_id", "location"]].rename(
                columns={"asset_location_id": "id", "location": "geometry"}
            ),
        ]
    )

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
        ]
    ]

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
    df_location_meter_policies = df_location_meter_policies[
        [
            "asset_location_id",
            "location",
            "meter_policy_id",
            "policy_json",
            "policy_arrow",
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
    return df_location_policies, df_geom, feature_lookup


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


def process_single_blockface(
    df_block: gpd.GeoDataFrame,
    df_location_policies: pd.DataFrame,
    df_geom: pd.DataFrame,
    feature_lookup: dict,
) -> list[dict]:
    """Process a single blockface through forward/backward passes and
        return policies.

    Returns:
        list: List of dicts with segment_id and policy_list for each segment.
    """
    blockface_results = []
    is_left_side_oneway = df_block["is_left_side_oneway"].iloc[0]

    # 1. Generate Log
    df_events = generate_event_log(
        df_block, df_location_policies, is_left_side_oneway, feature_lookup
    )

    # 2. Attach Geometry and Projection (Mercator for distance calc)
    df_events = pd.merge(df_events, df_geom, on="id", how="left")
    gdf_events = gpd.GeoDataFrame(
        df_events, geometry=df_events["geometry"], crs="EPSG:4326"
    ).to_crs(epsg=3395)

    # 3. Forward Pass
    df_fwd = run_policy_pass(gdf_events)

    # 4. Backward Pass
    gdf_events_bwd = gdf_events.iloc[::-1].reset_index(drop=True)
    gdf_events_bwd["direction"] = gdf_events_bwd["direction"].replace(
        {Direction.TOWARD: Direction.AWAY, Direction.AWAY: Direction.TOWARD}
    )
    df_bwd = run_policy_pass(gdf_events_bwd)

    # 5. Merge and Resolve Distances
    fwd_filtered = df_fwd[~pd.isna(df_fwd["policy"])].dropna(axis=1, how="all")
    bwd_filtered = df_bwd[~pd.isna(df_bwd["policy"])].dropna(axis=1, how="all")
    merged = pd.concat([fwd_filtered, bwd_filtered])

    if len(merged) == 0:
        # No interpreted rule is still explicit coverage, not a missing result.
        return [
            {"segment_id": segment_id, "policy_list": []}
            for segment_id in df_block["segment_id"]
        ]

    merged["segment"] = pd.Categorical(
        merged["segment"], categories=df_block["segment_id"], ordered=True
    )

    merged["policy_str"] = merged["policy"].apply(
        lambda x: json.dumps(x, sort_keys=True)
    )
    merged["comparison_key"] = merged["policy"].apply(policy_comparison_key)
    merged["source_identity"] = merged["policy"].apply(
        lambda policy: json.dumps(
            {"policy_id": policy["policy_id"]} if "policy_id" in policy else {},
            sort_keys=True,
        )
    )
    merged = merged.sort_values(
        by=["segment", "policy_str", "priority"]
    ).drop_duplicates(
        subset=["segment", "comparison_key", "source_identity"], keep="first"
    )

    merged = pd.merge(
        pd.DataFrame({"segment": df_block["segment_id"]}),
        merged,
        on="segment",
        how="left",
    )

    merged["policy"] = merged["policy"].where(pd.notna(merged["policy"]), None)

    # 6. Format Policy JSON per segment
    for segment_id in merged["segment"].unique():
        seg_policies = merged[merged["segment"] == segment_id].sort_values(
            by="priority"
        )
        policy_list = [
            row["policy"]
            for _, row in seg_policies.iterrows()
            if pd.notna(row["policy"])
        ]
        blockface_results.append({"segment_id": segment_id, "policy_list": policy_list})

    return blockface_results


def process_segment_policies(
    df_segments: gpd.GeoDataFrame,
    df_signs: pd.DataFrame,
    df_asset_locations: gpd.GeoDataFrame,
    df_sign_policies: pd.DataFrame,
    df_meter_policies: pd.DataFrame,
    df_nonsign_features: pd.DataFrame,
    default_parking_anytime: bool = False,
) -> pd.DataFrame | None:
    """Process all blockfaces to determine curb policies.

    Returns:
        pd.DataFrame: DataFrame with segment_id and policy_list columns,
            or None if no results.
    """
    df_location_policies, df_geom, feature_lookup = prepare_location_policies(
        df_segments,
        df_signs,
        df_asset_locations,
        df_sign_policies,
        df_meter_policies,
        df_nonsign_features,
    )

    all_blockface_results = []
    # Resolve small blockface inputs once instead of scanning all Boston assets
    # for every sign event on every blockface.
    policy_indices = df_location_policies.groupby("asset_location_id").indices
    geometry_index = df_geom.set_index("id", drop=False)

    for blockface, group in track(
        df_segments.groupby("blockface_id", sort=False),
        description="processing blockfaces",
    ):
        df_block = group.reset_index(drop=True)
        df_block = df_block.sort_values(by="segment_seq").reset_index(drop=True)

        # Validate blockface
        validate_blockface(df_block, blockface)

        # Handle empty blockfaces
        if len(df_block) == 1:
            if (
                df_block.iloc[0]["upstream_loc_list"] is None
                and df_block.iloc[0]["downstream_loc_list"] is None
            ):
                all_blockface_results.append(
                    {"segment_id": df_block.iloc[0]["segment_id"], "policy_list": []}
                )
                continue

        # Process blockface and collect results
        try:
            location_ids = {
                item
                for column in ("upstream_loc_list", "downstream_loc_list")
                for values in df_block[column]
                if values is not None
                for item in values
            }
            indices = [
                index for loc in location_ids for index in policy_indices.get(loc, [])
            ]
            geometry_ids = list(location_ids | set(df_block["segment_id"]))
            geometries = geometry_index.loc[
                [key for key in geometry_ids if key in geometry_index.index]
            ]
            results = process_single_blockface(
                df_block,
                df_location_policies.iloc[indices],
                geometries.reset_index(drop=True),
                feature_lookup,
            )
            all_blockface_results.extend(results)
        except Exception as e:
            logger.exception(f"Error processing blockface {blockface}: {e}")
            raise RuntimeError(
                f"Policy processing failed for blockface {blockface}"
            ) from e

    # Format Final Output
    if all_blockface_results:
        df_final = pd.DataFrame(all_blockface_results)
        expected = set(df_segments["segment_id"].map(str))
        actual = df_final["segment_id"].map(str)
        if actual.duplicated().any() or set(actual) != expected:
            raise RuntimeError(
                "Policy processing returned incomplete or duplicate coverage"
            )
        covered = df_segments.attrs.get("curb_cut_segments", set())
        if covered:
            from copy import deepcopy

            from curb_utils.curb_cuts import CURB_CUT_POLICY

            df_final["policy_list"] = [
                policies + [deepcopy(CURB_CUT_POLICY)]
                if str(segment) in covered and CURB_CUT_POLICY not in policies
                else policies
                for segment, policies in zip(
                    df_final["segment_id"], df_final["policy_list"], strict=True
                )
            ]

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
