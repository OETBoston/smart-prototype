"""Resumable source reading and preparation of a single citywide review snapshot."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections import defaultdict
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import geopandas as gpd
import pandas as pd
import yaml
from curb_utils.ai_client import init_gemini_client
from curb_utils.curb_cuts import CURB_CUT_POLICY, normalize_survey_cuts
from shapely.geometry import Point, mapping, shape
from sign_reader.evidence import assess_image, error_details

from .archive import read_photo
from .artifacts import digest, now, read_json, seal, verify, write_json
from .config import RefreshConfig
from .geometry import clip_path
from .reconcile import compose_interval, reconcile_readings
from .recovery import recovered_inputs
from .sources import ROOT, boundary, initialize


def identifier(value: str) -> str:
    return str(uuid5(NAMESPACE_URL, "boston-refresh/" + value))


def location_ids(value: object) -> list[str] | None:
    """Match PostgreSQL array decoding for the offline segmenter output."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, str):
        return [s.strip() for s in value.strip("{}").split(",") if s.strip()] or None
    return [str(item) for item in value] or None


def inputs(config: RefreshConfig) -> tuple[list[dict], list[dict]]:
    observations, attachments = [], []
    for source in ("cartegraph", "survey"):
        folder = config.run_directory / source
        verify(folder)
        observations.extend(read_json(folder / "observations.json"))
        for attachment in read_json(folder / "attachments.json"):
            attachments.append({**attachment, "folder": source})
    attachments.extend(recovered_inputs(config))
    keys = [row["observation_id"] for row in observations]
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate source observations")
    return observations, attachments


async def read_sources(
    config: RefreshConfig, limit: int | None = None, *, evaluate_rejected: bool = False
) -> dict:
    initialize(config)
    from .budget import ModelBudget

    if config.model_budget_usd is None:
        raise ValueError("Set the approved model-call budget before reading sources")
    budget = ModelBudget(
        config.run_directory / "model_budget.sqlite", config.model_budget_usd
    )
    observations, attachments = inputs(config)
    lookup = {o["observation_id"]: o for o in observations}
    photos = [a for a in attachments if a["status"] == "downloaded"]
    photos.sort(key=lambda a: (a["observation_id"], a["attachment_id"]))
    if limit is not None:
        if limit <= 0:
            raise ValueError("Image limit must be positive")
        photos = photos[:limit]
    contract = {
        "screen": config.screen_model.model_dump(mode="json"),
        "reader": config.reader_model.model_dump(mode="json"),
        "evaluate_rejected": evaluate_rejected,
    }
    # Prompt/schema hashes are checked by the image cache, not just model settings.
    from sign_reader.evidence import (
        READ_PROMPT,
        SCREEN_PROMPT,
        ImageEvidence,
        Screening,
    )

    contract.update(
        read_prompt=READ_PROMPT,
        screen_prompt=SCREEN_PROMPT,
        read_schema=ImageEvidence.model_json_schema(),
        screen_schema=Screening.model_json_schema(),
    )
    contract_id = hashlib.sha256(
        json.dumps(contract, sort_keys=True).encode()
    ).hexdigest()
    folder = config.run_directory / "readings" / contract_id
    if (folder / "manifest.json").exists():
        verify(folder)
        return read_json(folder / "report.json")
    write_json(folder / "contract.json", contract)
    locks = defaultdict(asyncio.Lock)
    semaphore = asyncio.Semaphore(config.concurrency)
    results, failures = [], []
    stop = asyncio.Event()
    started = time.monotonic()
    resumed = 0
    stop_request = config.run_directory / "stop_requested.json"

    def progress() -> None:
        elapsed = time.monotonic() - started
        write_json(
            folder / "progress.json",
            {
                "completed": len(results),
                "failed": len(failures),
                "selected": len(photos),
                "at": now(),
                "budget": budget.summary(),
                "concurrency": config.concurrency,
                "resumed_checkpoints": resumed,
                "newly_completed": len(results) - resumed,
                "elapsed_seconds": elapsed,
                "new_images_per_hour": (len(results) - resumed)
                * 3600
                / max(elapsed, 0.001),
            },
            immutable=False,
        )

    with init_gemini_client() as client:

        async def read_one(photo: dict) -> None:
            nonlocal resumed
            if stop.is_set():
                return
            key = identifier(photo["observation_id"] + ":" + photo["attachment_id"])
            checkpoint = folder / "records" / f"{key}.json"
            if checkpoint.exists():
                record = read_json(checkpoint)
                if record["sha256"] != photo["sha256"]:
                    raise ValueError("Reading checkpoint image changed")
                results.append(record)
                resumed += 1
                return
            try:
                async with semaphore, locks[photo["sha256"]]:
                    if stop.is_set():
                        return
                    data = await asyncio.to_thread(
                        read_photo, photo, config.run_directory / photo["folder"]
                    )
                    result = await assess_image(
                        client,
                        data,
                        photo["mime_type"],
                        screen_options=config.screen_model,
                        reader_options=config.reader_model,
                        cache_dir=ROOT / "output/boston_image_cache",
                        max_retries=config.max_retries,
                        evaluate_rejected=evaluate_rejected,
                        accounting=budget,
                        diagnostics_dir=config.run_directory
                        / "model_diagnostics"
                        / contract_id[:16],
                    )
                    record = {
                        **photo,
                        **result,
                        "reading_id": key,
                        "source": lookup[photo["observation_id"]]["source"],
                    }
                    write_json(checkpoint, record)
                    results.append(record)
            except Exception as exc:
                # Invalid model evidence is accounted for inside the reader.
                # Operational errors stop new requests instead of draining budget.
                stop.set()
                failures.append(
                    {
                        "reading_id": key,
                        "observation_id": photo["observation_id"],
                        "attachment_id": photo["attachment_id"],
                        **error_details(exc),
                    }
                )

        # A fixed worker pool keeps slots busy without a slow-image batch barrier.
        pending = iter(photos)

        async def worker() -> None:
            while not stop.is_set():
                if stop_request.exists():
                    stop.set()
                    return
                photo = next(pending, None)
                if photo is None:
                    return
                await read_one(photo)
                if len(results) % 32 == 0 or stop.is_set():
                    progress()

        await asyncio.gather(*(worker() for _ in range(config.concurrency)))
        progress()
    report = {
        "contract_id": contract_id,
        "complete": limit is None
        and not failures
        and not stop.is_set()
        and len(results) == len(photos),
        "stopped": stop.is_set(),
        "budget": budget.summary(),
        "selected_images": len(photos),
        "completed": len(results),
        "reading_exceptions": sum(bool(r.get("reading_error")) for r in results),
        "failures": failures,
        "source_attachments": len(attachments),
        "unsupported_images": sum(a["status"] != "downloaded" for a in attachments),
        "resumed_checkpoints": resumed,
        "newly_completed": len(results) - resumed,
        "elapsed_seconds": time.monotonic() - started,
        "concurrency": config.concurrency,
    }
    unique_usage = {}
    for result in results:
        for stage in (result["screening"], result.get("reading")):
            if stage:
                unique_usage[stage["key"]] = stage["usage"]
    report["unique_model_responses"] = len(unique_usage)
    report["tokens"] = sum(
        v.get("total_token_count") or 0 for v in unique_usage.values()
    )
    write_json(folder / "report.json", report, immutable=False)
    if report["complete"]:
        write_json(
            config.run_directory / "selected_reading.json", {"contract_id": contract_id}
        )
        seal(folder, {"contract_id": contract_id, "complete": True})
    return report


def geoframe(
    rows: list[dict], geometry: str = "geography", columns: list[str] | None = None
) -> gpd.GeoDataFrame:
    frame = pd.DataFrame(rows) if rows else pd.DataFrame(columns=columns or [geometry])
    frame[geometry] = frame[geometry].map(
        lambda value: shape(value) if isinstance(value, dict) else value
    )
    return gpd.GeoDataFrame(frame, geometry=geometry, crs=4326)


def frame_rows(frame: pd.DataFrame) -> list[dict]:
    output = []
    for _, row in frame.iterrows():
        result = {}
        for key, value in row.items():
            if hasattr(value, "geom_type"):
                value = mapping(value)
            elif isinstance(value, UUID):
                value = str(value)
            elif isinstance(value, (list, tuple)):
                value = [str(v) if isinstance(v, UUID) else v for v in value]
            elif value is not None and pd.api.types.is_scalar(value) and pd.isna(value):
                value = None
            elif hasattr(value, "item"):
                value = value.item()
            result[key] = value
        output.append(result)
    return output


def fresh_tables(
    config: RefreshConfig,
    observations: list[dict],
    attachments: list[dict],
    readings: list[dict],
) -> tuple[dict, list[dict]]:
    stamp = read_json(config.run_directory / "run_manifest.json")["created_at"]
    sign_job, cut_job = (
        identifier(config.run_id + ":signs"),
        identifier(config.run_id + ":cuts"),
    )
    sources = {
        kind: identifier("source:" + kind) for kind in ("cartegraph", "survey123")
    }
    tables = {
        key: [] for key in ("asset_locations", "signs", "images", "nonsign_features")
    }
    tables["data_sources"] = [
        {"data_source_id": value, "source_name": key} for key, value in sources.items()
    ]
    tables["asset_jobs"] = [
        {
            "job_id": value,
            "job_name": f"Boston {config.run_id} {kind}",
            "job_timestamp": stamp,
            "job_description": "Fresh source snapshot; see frozen run manifest",
        }
        for value, kind in ((sign_job, "signs"), (cut_job, "surveyed curb cuts"))
    ]
    seen_locations = set()
    photos = defaultdict(list)
    evidence = defaultdict(list)
    for row in readings:
        evidence[row["observation_id"]].append(row)
    for attachment in attachments:
        if attachment["status"] == "downloaded":
            photos[attachment["observation_id"]].append(attachment)
    sign_ids = set()
    for observation in observations:
        oid = observation["observation_id"]
        observed = evidence[oid]
        parent_only = (
            observation["source"] == "survey123"
            and observation.get("source_layer") == config.survey.parent_layer_id
        )
        has_sign = any(
            record.get("reading")
            and any(
                face["role"] == "main" for face in record["reading"]["result"]["signs"]
            )
            for record in observed
        )
        explicitly_irrelevant = bool(observed) and all(
            record["screening"]["result"]["relevant"] == "no"
            or record["screening"]["result"]["sign_present"] == "no"
            for record in observed
        )
        if (parent_only and not has_sign) or explicitly_irrelevant:
            continue
        location = identifier(observation["location_identity"])
        source = sources[observation["source"]]
        if location not in seen_locations:
            tables["asset_locations"].append(
                {
                    "asset_location_id": location,
                    "data_source_id": source,
                    "job_id": sign_job,
                    "source_location_id": observation["location_identity"],
                    "location": mapping(
                        Point(observation["longitude"], observation["latitude"])
                    ),
                }
            )
            seen_locations.add(location)
        sign_id = identifier(oid)
        sign_ids.add(sign_id)
        tables["signs"].append(
            {
                "sign_id": sign_id,
                "sign_location_id": location,
                "data_source_id": source,
                "job_id": sign_job,
                "source_sign_id": oid,
                "added_date": stamp,
                "sign_removed_date": None,
                "sign_type_code": None,
                "sign_notes": "Evidence retained in source_observations",
            }
        )
        for photo in photos[oid]:
            tables["images"].append(
                {
                    "image_id": identifier(oid + ":" + photo["attachment_id"]),
                    "sign_id": sign_id,
                    "data_source_id": source,
                    "job_id": sign_job,
                    "source_image_id": photo["attachment_id"],
                    "image_date": stamp,
                    "uri": photo.get("archive_uri")
                    or str(config.run_directory / photo["folder"] / photo["path"]),
                }
            )
    parents = read_json(config.run_directory / "survey/parents.json")
    cuts, exceptions = normalize_survey_cuts(
        parents, config.survey.service_url, config.survey.parent_layer_id
    )
    if config.curb_cuts_enabled:
        for cut in cuts:
            tables["asset_locations"].append(
                {
                    "asset_location_id": cut["asset_location_id"],
                    "data_source_id": sources["survey123"],
                    "job_id": cut_job,
                    "source_location_id": cut["source_location_id"],
                    "location": mapping(Point(cut["longitude"], cut["latitude"])),
                }
            )
            tables["nonsign_features"].append(
                {
                    "feature_id": cut["feature_id"],
                    "feature_location": cut["asset_location_id"],
                    "feature_type": "curb_cut",
                    "feature_description": json.dumps(cut, sort_keys=True),
                    "width_ft": cut["width_ft"],
                }
            )
    return tables, exceptions


def prepare(config: RefreshConfig) -> dict:
    from .preparation import progress

    try:
        result = _prepare(config)
    except Exception as exc:
        progress(
            config,
            "failed",
            error=type(exc).__name__,
            detail=str(exc)[:1000],
            diagnostics=getattr(exc, "diagnostics", {}),
        )
        raise
    progress(config, "complete", segments=result["segments"])
    return result


def _prepare(config: RefreshConfig) -> dict:
    from .preparation import fingerprint, progress

    if (config.run_directory / "prepared/manifest.json").exists():
        prepared = verify(config.run_directory / "prepared")
        if prepared["config"] != config.model_dump(mode="json"):
            raise ValueError("Prepared configuration changed; start a new run")
        return prepared
    checkpoint = config.run_directory / "preparation_checkpoint"
    if (checkpoint / "manifest.json").exists():
        progress(config, "verifying_preparation_checkpoint")
        manifest = verify(checkpoint)
        if manifest["preparation_fingerprint"] != fingerprint(config):
            raise ValueError("Preparation checkpoint inputs or producing code changed")
        return _finish_preparation(config, manifest)
    progress(config, "verifying_frozen_inputs")
    producing_inputs = fingerprint(config)
    observations, attachments = inputs(config)
    verify(config.run_directory / "support")
    selected = read_json(config.run_directory / "selected_reading.json")
    reading_dir = config.run_directory / "readings" / selected["contract_id"]
    verify(reading_dir)
    progress(config, "loading_saved_readings")
    readings = [
        read_json(path) for path in sorted((reading_dir / "records").glob("*.json"))
    ]
    match_path = config.run_directory / "sign_matches.json"
    matches = read_json(match_path) if match_path.exists() else {}
    progress(config, "reconciling_evidence", images=len(readings))
    candidates, evidence_audit = reconcile_readings(readings, matches)
    tables, cut_exceptions = fresh_tables(config, observations, attachments, readings)
    support = {
        table: read_json(config.run_directory / "support" / f"{table}.json")
        for table in (
            "curb_blockfaces",
            "asset_locations",
            "nonsign_features",
            "meter_policies",
        )
    }
    from curb_segmenter.config import CurbSegmenterConfig
    from curb_segmenter.core import run_curb_segmentation_pipeline
    from policy_applier.core import process_segment_policies

    defaults = yaml.safe_load(
        (ROOT / "packages/curb-segmenter/src/curb_segmenter/config.yaml").read_text()
    )
    defaults.update(
        db_schema=config.processing_schema,
        debug_mode=True,
        job_name=f"Boston {config.run_id}",
        final_output_dir=str(config.run_directory / "segments"),
        source_jobs={
            **{
                k: str(getattr(config.support, k))
                for k in (
                    "blockface_creator",
                    "fire_hydrant",
                    "bus_stop",
                    "parking_meters",
                )
            },
            "parking_sign": identifier(config.run_id + ":signs"),
            "curb_cut": identifier(config.run_id + ":cuts")
            if config.curb_cuts_enabled
            else None,
        },
        snap_tolerance_ft=config.snap_tolerance_ft,
        # Keep positive asset intervals until the existing tiny-segment merge.
        # The shared half-foot filter otherwise leaves holes beside hydrants
        # and bus stops. Only numerical zero-length intervals are discarded here.
        min_segment_len_ft=1e-6,
    )
    segment_config = CurbSegmenterConfig.model_validate(defaults)
    faces = geoframe(support["curb_blockfaces"])
    locations = geoframe(
        support["asset_locations"] + tables["asset_locations"], "location"
    )
    location_map = {
        row["asset_location_id"]: row["location"] for row in frame_rows(locations)
    }
    assets = {}
    for kind, id_column, loc_ids in (
        ("parking_sign", "ps_id", [row["sign_location_id"] for row in tables["signs"]]),
        (
            "fire_hydrant",
            "fh_id",
            [
                row["feature_location"]
                for row in support["nonsign_features"]
                if row["feature_type"] == "fire_hydrant"
            ],
        ),
        (
            "bus_stop",
            "bs_id",
            [
                row["feature_location"]
                for row in support["nonsign_features"]
                if row["feature_type"] == "bus_stop"
            ],
        ),
        (
            "parking_meters",
            "mp_id",
            [
                row[key]
                for row in support["meter_policies"]
                for key in ("start_asset_location_id", "end_asset_location_id")
            ],
        ),
    ):
        assets[kind] = geoframe(
            [
                {id_column: key, "geometry": location_map[key]}
                for key in sorted(set(loc_ids))
            ],
            "geometry",
            [id_column, "geometry"],
        ).to_crs(2249)
    assets["curb_cut"] = geoframe(
        [
            {
                "feature_id": row["feature_id"],
                "width_ft": row["width_ft"],
                "geometry": location_map[row["feature_location"]],
            }
            for row in tables["nonsign_features"]
        ],
        "geometry",
        ["feature_id", "width_ft", "geometry"],
    )
    from .validation import sign_locations

    progress(config, "snapping_sign_locations")
    assets["parking_sign"], location_audit = sign_locations(
        assets["parking_sign"], faces, config.snap_tolerance_ft
    )
    snapped_locations = set(assets["parking_sign"]["ps_id"])
    progress(config, "segmenting_blockfaces", blockfaces=len(faces))
    segments = run_curb_segmentation_pipeline(
        segment_config, faces.to_crs(2249), assets, write_outputs=False
    )
    # Catch geometry failures before spending time propagating/composing policies.
    from shapely.prepared import prep

    from .validation import coverage

    polygon = boundary(config)
    prep(polygon)
    lengths = faces.to_crs(2249).geometry.length
    minimum = segment_config.min_curb_len_ft - segment_config.eps_fraction
    short_faces = [
        {
            "blockface_id": str(row.blockface_id),
            "reason": "below_existing_minimum_length",
            "length_ft": float(lengths.loc[index]),
        }
        for index, row in faces[lengths < minimum].iterrows()
    ]
    short_faces.extend(segments.attrs.get("dropped_blockfaces", []))
    excluded = {row["blockface_id"] for row in short_faces}
    progress(config, "validating_segmentation", segments=len(segments))
    coverage(
        faces[~faces.blockface_id.map(str).isin(excluded)],
        [
            {
                "segment_id": f"{row.segment_id}:{index}",
                "blockface_id": str(row.blockface_id),
                "geography": mapping(part),
            }
            for row in segments.to_crs(4326).itertuples()
            for index, part in enumerate(clip_path(row.geography, polygon))
        ],
        polygon,
    )
    cut_audit = segments.attrs.get("cut_audit", [])
    memberships = segments.attrs.get(
        "cut_memberships", pd.DataFrame(columns=["segment_id", "feature_id"])
    )
    for column in ("upstream_loc_list", "downstream_loc_list"):
        segments[column] = segments[column].map(location_ids)
    # Stable final identities are assigned after clipping; cached evidence may be
    # regenerated without exposing random internal segmentation IDs to the API.
    known_signs = {
        row["source_sign_id"]: row["sign_id"]
        for row in tables["signs"]
        if row["sign_location_id"] in snapped_locations
    }
    sign_policies = []
    for candidate in candidates:
        if candidate["status"] != "ready":
            continue
        oid = next(
            (oid for oid in candidate["observation_ids"] if oid in known_signs), None
        )
        if oid is None:
            candidate.update(
                status="partial", policy=None, exceptions=["unresolved_source_location"]
            )
            continue
        sign_policies.append(
            {
                "sign_policy_id": candidate["candidate_id"],
                "sign_id": known_signs[oid],
                "policy_json": {
                    **candidate["policy"],
                    "policy_id": candidate["candidate_id"],
                },
                "policy_arrow": candidate["arrow"]
                if candidate["arrow"] != "none"
                else None,
            }
        )
    # Match psycopg's decoded JSONB input; the event log serializes it once.
    policy_frame = pd.DataFrame(
        sign_policies,
        columns=["sign_policy_id", "sign_id", "policy_json", "policy_arrow"],
    )
    meter_frame = pd.DataFrame(
        support["meter_policies"],
        columns=[
            "meter_policy_id",
            "start_asset_location_id",
            "end_asset_location_id",
            "policy_json",
        ],
    )
    meter_frame["policy_json"] = meter_frame["policy_json"].map(
        lambda p: json.loads(p) if isinstance(p, str) else p
    )
    progress(config, "applying_policies", segments=len(segments))
    applied = process_segment_policies(
        segments,
        pd.DataFrame(tables["signs"], columns=["sign_id", "sign_location_id"]),
        locations,
        policy_frame,
        meter_frame,
        pd.DataFrame(
            support["nonsign_features"] + tables["nonsign_features"],
            columns=["feature_location", "feature_type"],
        ),
        False,
    )
    if applied is None:
        raise ValueError("No segment policy coverage")
    by_segment = {
        str(row.segment_id): json.loads(row.policy_list) for row in applied.itertuples()
    }
    candidate_map = {row["candidate_id"]: row for row in candidates}
    cut_members = defaultdict(list)
    for row in memberships.itertuples():
        cut_members[str(row.segment_id)].append(str(row.feature_id))
    progress(config, "composing_and_clipping", segments=len(segments))
    final, audit = [], []
    # Any incompletely read sign marks its associated blockface for review; its
    # unknown arrow cannot safely establish a smaller extent.
    ready_signs = {p["sign_id"] for p in sign_policies}
    partial_observations = {
        oid
        for c in candidates
        if c["status"] != "ready"
        for oid in c["observation_ids"]
    }
    partial_locations = {
        row["sign_location_id"]
        for row in tables["signs"]
        if row["sign_id"] not in ready_signs
        or row["source_sign_id"] in partial_observations
    }
    partial_faces = set()
    for entry in location_audit:
        if entry["status"] == "ambiguous":
            partial_faces.update(entry["blockface_ids"])
    for row in segments.itertuples():
        if (
            set(row.upstream_loc_list or []) & partial_locations
            or set(row.downstream_loc_list or []) & partial_locations
        ):
            partial_faces.add(str(row.blockface_id))
    for _, row in segments.to_crs(4326).iterrows():
        sid = str(row["segment_id"])
        policies, decisions = compose_interval(by_segment[sid], candidate_map)
        features = sorted(set(cut_members[sid]))
        if features and CURB_CUT_POLICY not in policies:
            policies.append(CURB_CUT_POLICY)
        unresolved = any(item["action"] == "unresolved" for item in decisions)
        status = (
            "unresolved"
            if unresolved
            else "partial"
            if str(row["blockface_id"]) in partial_faces
            else "known"
            if policies
            else "unknown"
        )
        for part in clip_path(row["geography"], polygon):
            zone_id = identifier(f"zone:{row['blockface_id']}:{part.wkb_hex}")
            final.append(
                {
                    "segment_id": zone_id,
                    "blockface_id": str(row["blockface_id"]),
                    "geography": mapping(part),
                    "is_left_side_oneway": bool(row["is_left_side_oneway"]),
                    "policy_list": policies,
                    "curb_cut_feature_ids": features,
                    "review_status": status,
                }
            )
            audit.append(
                {"segment_id": zone_id, "status": status, "policy_decisions": decisions}
            )
    if not final:
        raise ValueError("No final Boston coverage")
    # Save the expensive build before the spatial gate. Only a fully validated
    # candidate is copied to prepared/ and becomes eligible for review/loading.
    folder = checkpoint
    progress(config, "saving_preparation_checkpoint", segments=len(final))
    write_json(folder / "fresh_tables.json", tables)
    write_json(folder / "sign_policies.json", sign_policies)
    write_json(folder / "candidates.json", candidates)
    write_json(folder / "readings.json", readings)
    write_json(folder / "observations.json", observations)
    write_json(folder / "evidence_audit.json", evidence_audit)
    write_json(folder / "location_audit.json", location_audit)
    write_json(folder / "blockface_exceptions.json", short_faces)
    write_json(folder / "segmenter_config.json", segment_config.model_dump(mode="json"))
    write_json(
        folder / "cut_audit.json",
        {"source_exceptions": cut_exceptions, "geometry": cut_audit},
    )
    write_json(folder / "segments.json", final)
    write_json(folder / "composition_audit.json", audit)
    if fingerprint(config) != producing_inputs:
        raise ValueError(
            "Preparation inputs or producing code changed during the build"
        )
    manifest = seal(
        folder,
        {
            "prepared_at": now(),
            "preparation_fingerprint": producing_inputs,
            "segments": len(final),
            "candidates": len(candidates),
            "ready": sum(c["status"] == "ready" for c in candidates),
            "reading_contract": selected["contract_id"],
            "config": config.model_dump(mode="json"),
            "source_manifests": {
                name: digest(config.run_directory / name / "manifest.json")
                for name in ("support", "survey", "cartegraph")
                + (("image_recovery",) if config.recover_images else ())
            },
            "boundary_sha256": digest(config.run_directory / "boundary.geojson"),
        },
    )
    return _finish_preparation(config, manifest)


def _finish_preparation(config: RefreshConfig, manifest: dict) -> dict:
    import shutil

    from .preparation import progress
    from .validation import coverage

    folder = config.run_directory / "preparation_checkpoint"
    progress(config, "validating_coverage", segments=manifest["segments"])
    faces = geoframe(read_json(config.run_directory / "support/curb_blockfaces.json"))
    exceptions = read_json(folder / "blockface_exceptions.json")
    excluded = {row["blockface_id"] for row in exceptions}
    final = read_json(folder / "segments.json")
    spatial_validation = coverage(
        faces[~faces.blockface_id.map(str).isin(excluded)], final, boundary(config)
    )
    spatial_validation["documented_blockface_exceptions"] = len(exceptions)
    destination = config.run_directory / "prepared"
    destination.mkdir(exist_ok=True)
    progress(config, "saving_validated_preparation", segments=len(final))
    for relative, expected in manifest["sha256"].items():
        target = destination / relative
        if target.exists():
            if digest(target) != expected:
                raise ValueError(f"Prepared evidence changed: {relative}")
        else:
            temp = config.run_directory / f".preparing-{uuid4().hex}.tmp"
            try:
                shutil.copyfile(folder / relative, temp)
                temp.replace(target)
            finally:
                temp.unlink(missing_ok=True)
    write_json(destination / "geometry_validation.json", spatial_validation)
    return seal(
        destination,
        {
            **{key: value for key, value in manifest.items() if key != "sha256"},
            "preparation_checkpoint_sha256": digest(folder / "manifest.json"),
            "validated_at": now(),
        },
    )
