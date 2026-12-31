"""Fresh source acquisition with attachment retention and record reconciliation."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import requests
from PIL import Image
from shapely.geometry import Point, shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from .artifacts import digest, now, read_json, seal, verify, write_json
from .config import RefreshConfig

ROOT = Path(__file__).resolve().parents[3]


def survey_client(config: RefreshConfig) -> object:
    sys.path.insert(0, str(ROOT / "packages/sign-loader/src/sign_loader"))
    from survey123 import _build_client

    return _build_client(config.survey.model_dump())


def initialize(config: RefreshConfig) -> None:
    directory = config.run_directory
    directory.mkdir(parents=True, exist_ok=True)
    contract = config.model_dump(mode="json")
    config_hash = hashlib.sha256(
        json.dumps(contract, sort_keys=True).encode()
    ).hexdigest()
    config_path = directory / "config_versions" / f"{config_hash}.json"
    write_json(config_path, contract)
    code = {
        str(path.relative_to(ROOT)).replace("\\", "/"): digest(path)
        for pattern in (
            "src/smart_prototype/boston_refresh/*.py",
            "packages/sign-reader/src/sign_reader/evidence.py",
            "packages/curb-utils/src/curb_utils/ai_client/*.py",
            "packages/curb-utils/src/curb_utils/policy_composition.py",
            "packages/curb-utils/src/curb_utils/curb_cuts.py",
            "packages/curb-segmenter/src/curb_segmenter/*.py",
            "packages/policy-applier/src/policy_applier/**/*.py",
            "sql_schema/migrations/20261021_boston_review_evidence.sql",
        )
        for path in ROOT.glob(pattern)
    }
    code_hash = hashlib.sha256(json.dumps(code, sort_keys=True).encode()).hexdigest()
    write_json(directory / "code_versions" / f"{code_hash}.json", code)
    manifest = directory / "run_manifest.json"
    if not manifest.exists():
        write_json(
            manifest,
            {
                "created_at": now(),
                "initial_config_sha256": digest(config_path),
                "processing_schema": config.processing_schema,
                "review_schema": config.review_schema,
                "cut_semantics": {
                    "units": config.cut_width_unit,
                    "coordinates": config.cut_point_meaning,
                },
                "production_routing": "unchanged",
                "manual_override_integration": "deferred",
            },
        )


def boundary(config: RefreshConfig) -> BaseGeometry:
    path = config.run_directory / "boundary.geojson"
    if not path.exists():
        response = requests.get(
            config.boundary_url,
            params={
                "where": config.boundary_where,
                "outFields": "*",
                "outSR": 4326,
                "returnGeometry": "true",
                "f": "geojson",
            },
            timeout=60,
        )
        response.raise_for_status()
        data = response.json()
        if not data.get("features") or data.get("exceededTransferLimit"):
            raise ValueError("Missing or incomplete official Boston boundary")
        write_json(path, data)
    data = read_json(path)
    polygon = unary_union([shape(row["geometry"]) for row in data["features"]])
    if polygon.is_empty or not polygon.is_valid:
        raise ValueError("Invalid Boston boundary")
    return polygon


def classify_point(lon: object, lat: object, polygon) -> str:
    try:
        lon, lat = float(lon), float(lat)
    except (TypeError, ValueError):
        return "invalid_coordinates"
    if not (
        math.isfinite(lon)
        and math.isfinite(lat)
        and -180 <= lon <= 180
        and -90 <= lat <= 90
    ):
        return "invalid_coordinates"
    return "selected" if polygon.covers(Point(lon, lat)) else "outside_boston"


class UnsupportedImage(ValueError):
    def __init__(self, original: dict) -> None:
        super().__init__("Original retained but not a supported image")
        self.original = original


def save_photo(directory: Path, data: bytes, archive: str | None = None) -> dict:
    from .archive import put_photo

    original = put_photo(data, directory, archive)
    try:
        with Image.open(io.BytesIO(data)) as img:
            width, height, image_format = img.width, img.height, img.format
            img.verify()
    except (ValueError, OSError) as exc:
        raise UnsupportedImage(original) from exc
    mime = Image.MIME.get(image_format)
    if mime not in {
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/heic",
        "image/heif",
    }:
        raise UnsupportedImage(original)
    return {
        **original,
        "mime_type": mime,
        "width": width,
        "height": height,
    }


def freeze_survey(config: RefreshConfig) -> dict:
    initialize(config)
    directory = config.run_directory / "survey"
    if (directory / "manifest.json").exists():
        return verify(directory)
    directory.mkdir(parents=True, exist_ok=True)
    polygon, client = boundary(config), survey_client(config)
    layers = [config.survey.parent_layer_id, config.survey.repeat_layer_id]
    raw_path = directory / "raw.json"
    if not raw_path.exists():
        metadata = {str(layer): client.layer_info(layer) for layer in layers}
        before = {str(layer): client.query_count(layer) for layer in layers}
        payloads = {
            str(layer): client.query_layer(layer, return_geometry=layer == layers[0])
            for layer in layers
        }
        after = {str(layer): client.query_count(layer) for layer in layers}
        after_metadata = {str(layer): client.layer_info(layer) for layer in layers}
        for key, payload in payloads.items():
            if before[key] != after[key] or len(payload["features"]) != before[key]:
                raise ValueError(
                    "Survey changed or pagination was incomplete; retry snapshot"
                )
            if metadata[key].get("editingInfo") != after_metadata[key].get(
                "editingInfo"
            ):
                raise ValueError("Survey was edited during snapshot; retry")
        write_json(
            raw_path, {"captured_at": now(), "metadata": metadata, "layers": payloads}
        )
    raw = read_json(raw_path)
    parents = raw["layers"][str(layers[0])]["features"]
    repeats = raw["layers"][str(layers[1])]["features"]
    selected, exclusions = [], []
    for row in parents:
        geom, attrs = row.get("geometry") or {}, row["attributes"]
        status = classify_point(geom.get("x"), geom.get("y"), polygon)
        if status == "selected":
            selected.append(row)
        else:
            exclusions.append(
                {"parent_id": attrs.get("globalid"), "status": status, "geometry": geom}
            )

    def gid(value: object) -> str:
        from uuid import UUID

        return str(UUID(str(value).strip("{}")))

    parent_map = {gid(row["attributes"]["globalid"]): row for row in selected}
    if len(parent_map) != len(selected):
        raise ValueError("Duplicate Survey123 parent GlobalIDs")
    matched = [
        row for row in repeats if gid(row["attributes"]["parentglobalid"]) in parent_map
    ]
    write_json(directory / "parents.json", selected)
    write_json(directory / "repeats.json", matched)
    write_json(directory / "excluded.json", exclusions)
    observations, attachments, errors = [], [], []
    for layer, features in ((layers[0], selected), (layers[1], matched)):
        for row in features:
            attrs = row["attributes"]
            source_id = gid(attrs["globalid"])
            parent_id = (
                source_id if layer == layers[0] else gid(attrs["parentglobalid"])
            )
            point = parent_map[parent_id]["geometry"]
            observation_id = f"survey123:{layer}:{source_id}"
            observations.append(
                {
                    "observation_id": observation_id,
                    "source": "survey123",
                    "source_id": source_id,
                    "parent_id": parent_id,
                    "longitude": point["x"],
                    "latitude": point["y"],
                    "source_layer": layer,
                    "source_url": config.survey.service_url,
                    "source_attributes": attrs,
                    "observed_at": None,
                    "location_identity": f"survey123:{parent_id}",
                }
            )
            checkpoint = directory / "attachment_checks" / f"{layer}_{source_id}.json"
            if checkpoint.exists():
                records = read_json(checkpoint)
            else:
                records = []
                layer_attachments = (
                    client.get_attachments(layer, attrs["objectid"])
                    if raw["metadata"][str(layer)].get("hasAttachments", False)
                    else []
                )
                for item in layer_attachments:
                    item_record = {
                        "observation_id": observation_id,
                        "attachment_id": str(item["id"]),
                        "source_metadata": item,
                    }
                    data = client.download_attachment(
                        layer, attrs["objectid"], item["id"]
                    )
                    try:
                        item_record.update(
                            save_photo(directory, data, config.archive_prefix),
                            status="downloaded",
                        )
                    except UnsupportedImage as exc:
                        item_record.update(
                            **exc.original,
                            status="unsupported_image",
                            error=type(exc).__name__,
                        )
                    # Network failures escape so a resumed snapshot retries them.
                    records.append(item_record)
                write_json(checkpoint, records)
            attachments.extend(records)
            if not records:
                errors.append(
                    {"observation_id": observation_id, "reason": "no_attachment"}
                )
    # A long attachment download must not mix edits with earlier parent records.
    for layer in layers:
        if client.layer_info(layer).get("editingInfo") != raw["metadata"][
            str(layer)
        ].get("editingInfo"):
            raise ValueError(
                "Survey changed during attachment capture; start a new run"
            )
    write_json(directory / "observations.json", observations)
    write_json(directory / "attachments.json", attachments)
    write_json(directory / "exceptions.json", errors)
    return seal(
        directory,
        {
            "captured_at": raw["captured_at"],
            "parents": len(selected),
            "repeats": len(matched),
            "attachments": len(attachments),
            "service_url": config.survey.service_url,
        },
    )


def require_fresh(timestamp: str, hours: int) -> None:
    value = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if value.tzinfo is None or not timedelta(minutes=-5) <= datetime.now(
        UTC
    ) - value <= timedelta(hours=hours):
        raise ValueError(
            "Cartegraph refresh timestamp is missing, stale, or in the future"
        )


def cartegraph_rows(config: RefreshConfig) -> tuple[list[dict], dict]:
    source = config.cartegraph
    if source.export_path:
        if not source.export_refreshed_at or not source.export_lineage:
            raise ValueError(
                "Fresh export requires upstream refresh timestamp and job lineage"
            )
        require_fresh(source.export_refreshed_at, source.max_age_hours)
        with source.export_path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        return rows, {
            "export_sha256": digest(source.export_path),
            "refreshed_at": source.export_refreshed_at,
            "lineage": source.export_lineage,
        }
    if source.ckan_resource_id and not source.dataset:
        endpoint = "https://data.boston.gov/api/3/action/resource_show"

        def metadata() -> dict:
            response = requests.get(
                endpoint, params={"id": source.ckan_resource_id}, timeout=60
            )
            response.raise_for_status()
            payload = response.json()
            if not payload.get("success"):
                raise ValueError("Cartegraph CKAN metadata request failed")
            return payload["result"]

        before = metadata()
        stamp = str(before.get("last_modified") or "")
        # CKAN timestamps are UTC, serialized without an offset.
        stamp = stamp if stamp.endswith("Z") or "+" in stamp else stamp + "+00:00"
        require_fresh(stamp, source.max_age_hours)
        response = requests.get(before["url"], timeout=(15, 300))
        response.raise_for_status()
        after = metadata()
        if (
            before.get("last_modified") != after.get("last_modified")
            or before["url"] != after["url"]
        ):
            raise ValueError("Cartegraph publication changed during download")
        rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        return rows, {
            "resource": before,
            "refreshed_at": stamp,
            "csv_sha256": hashlib.sha256(response.content).hexdigest(),
            "lineage": (
                "05_chained_cartegraph_weekly_selfscheduled -> "
                "open_prod.cartegraph_signs_join_attachments_ckan"
            ),
            "cadence": "weekly Sunday; verified against analytics-airflow-gcp",
            "limitations": [
                "Published feed excludes linked attachments; "
                "observation dates are not export dates"
            ],
        }
    if not source.dataset or not re.fullmatch(r"[\w-]+\.\w+", source.dataset):
        raise ValueError(
            "Configure the authoritative Cartegraph BigQuery project.dataset"
        )
    if not re.fullmatch(r"\w+", source.freshness_column):
        raise ValueError("Invalid freshness column")
    from google.cloud import bigquery

    client = bigquery.Client(project=source.dataset.split(".")[0])
    stamp = now()
    job_config = bigquery.QueryJobConfig(
        maximum_bytes_billed=source.maximum_bytes_billed
    )
    freshness = {}
    for table in ("stg_cartegraph", "stg_cartegraph_attachments"):
        query = (
            f"SELECT MAX(`{source.freshness_column}`) stamp "
            f"FROM `{source.dataset}.{table}` "
            f"FOR SYSTEM_TIME AS OF TIMESTAMP('{stamp}')"
        )
        job = client.query(query, job_config=job_config)
        row = next(iter(job.result()))
        if row.stamp is None:
            raise ValueError(f"Cannot establish refresh timestamp for {table}")
        require_fresh(row.stamp.isoformat(), source.max_age_hours)
        freshness[table] = {"refreshed_at": row.stamp.isoformat(), "job_id": job.job_id}
    query = f"""SELECT TO_JSON_STRING(s) asset, TO_JSON_STRING(a) attachment
    FROM `{source.dataset}.stg_cartegraph` FOR SYSTEM_TIME AS OF TIMESTAMP('{stamp}') s
    LEFT JOIN `{source.dataset}.stg_cartegraph_attachments`
    FOR SYSTEM_TIME AS OF TIMESTAMP('{stamp}') a
    ON s.cartegraph_id = a.cartegraph_id"""
    job = client.query(query, job_config=job_config)
    rows = []
    for row in job.result():
        asset, attachment = json.loads(row.asset), json.loads(row.attachment)
        rows.append(
            {**asset, **(attachment or {}), "_asset": asset, "_attachment": attachment}
        )
    return rows, {
        "dataset": source.dataset,
        "snapshot_at": stamp,
        "query_job": job.job_id,
        "upstream": freshness,
    }


def normalize_cartegraph(rows: list[dict], polygon) -> tuple[list[dict], list[dict]]:
    groups, excluded = defaultdict(list), []
    for index, row in enumerate(rows):
        source_id = row.get("cartegraph_id") or row.get("oid")
        status = classify_point(row.get("longitude"), row.get("latitude"), polygon)
        if not source_id:
            status = "missing_source_id"
        if str(row.get("asset_status_field", "")).lower() in {
            "removed",
            "missing",
            "proposed",
        }:
            status = "inactive_asset"
        if status != "selected":
            excluded.append(
                {"source_index": index, "source_id": source_id, "reason": status}
            )
        else:
            groups[str(source_id)].append(row)
    observations = []
    for source_id, records in sorted(groups.items()):
        coordinates = {(float(r["longitude"]), float(r["latitude"])) for r in records}
        if len(coordinates) != 1:
            excluded.append(
                {"source_id": source_id, "reason": "conflicting_coordinates"}
            )
            continue
        lon, lat = next(iter(coordinates))
        attachments = {}
        for row in records:
            uri = row.get("attachment_public_url")
            if uri:
                identity = str(
                    row.get("attachment_oid")
                    or hashlib.sha256(uri.encode()).hexdigest()
                )
                if identity in attachments and attachments[identity]["uri"] != uri:
                    raise ValueError("Conflicting Cartegraph attachment identity")
                attachments[identity] = {"attachment_id": identity, "uri": uri}
        observations.append(
            {
                "observation_id": f"cartegraph:{source_id}",
                "source": "cartegraph",
                "source_id": source_id,
                "longitude": lon,
                "latitude": lat,
                "location_identity": f"cartegraph:{source_id}",
                "observed_at": None,
                "source_records": records,
                "attachments": list(attachments.values()),
            }
        )
    return observations, excluded


def freeze_cartegraph(config: RefreshConfig) -> dict:
    initialize(config)
    directory = config.run_directory / "cartegraph"
    if (directory / "manifest.json").exists():
        return verify(directory)
    directory.mkdir(exist_ok=True)
    raw_path = directory / "raw.json"
    if not raw_path.exists():
        rows, lineage = cartegraph_rows(config)
        write_json(raw_path, {"rows": rows, "lineage": lineage, "captured_at": now()})
    raw = read_json(raw_path)
    observations, excluded = normalize_cartegraph(raw["rows"], boundary(config))
    attachments = []
    from sign_reader.io_utils.image_utils import get_image

    def download(observation: dict) -> list[dict]:
        records = []
        for item in observation["attachments"]:
            key = hashlib.sha256(
                (observation["observation_id"] + item["attachment_id"]).encode()
            ).hexdigest()
            checkpoint = directory / "attachment_checks" / f"{key}.json"
            if checkpoint.exists():
                record = read_json(checkpoint)
            else:
                record = {**item, "observation_id": observation["observation_id"]}
                try:
                    data = get_image(item["uri"])
                except requests.HTTPError as exc:
                    if exc.response is None or exc.response.status_code not in {
                        404,
                        410,
                    }:
                        raise
                    record.update(
                        status="missing_attachment",
                        http_status=exc.response.status_code,
                    )
                    write_json(checkpoint, record)
                    records.append(record)
                    continue
                try:
                    record.update(
                        save_photo(directory, data, config.archive_prefix),
                        status="downloaded",
                    )
                except UnsupportedImage as exc:
                    record.update(
                        status="unsupported_image",
                        error=type(exc).__name__,
                        **exc.original,
                    )
                write_json(checkpoint, record)
            records.append(record)
        return records

    with ThreadPoolExecutor(max_workers=min(config.concurrency * 4, 32)) as pool:
        for offset in range(0, len(observations), 256):
            for records in pool.map(download, observations[offset : offset + 256]):
                attachments.extend(records)
            write_json(
                directory / "progress.json",
                {
                    "processed_observations": min(offset + 256, len(observations)),
                    "total_observations": len(observations),
                    "attachments": len(attachments),
                    "at": now(),
                },
                immutable=False,
            )
    write_json(directory / "observations.json", observations)
    write_json(directory / "attachments.json", attachments)
    write_json(directory / "excluded.json", excluded)
    return seal(
        directory,
        {
            "captured_at": raw["captured_at"],
            "lineage": raw["lineage"],
            "observations": len(observations),
            "attachments": len(attachments),
        },
    )
