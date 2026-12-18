"""Lossless Survey123 capture and verified, resumable publication to GCS."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import mimetypes
import os
import re
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import google_crc32c
import requests
from google.api_core.exceptions import NotFound
from google.cloud import storage
from PIL import Image

SERVICE_URL = (
    "https://services.arcgis.com/sFnw0xNflSi8J0uh/arcgis/rest/services/"
    "service_80d5dd0ee96e40f98b991a3234dabe00/FeatureServer"
)
DESTINATION = "gs://smart-cds-datasources/survey123"
ATTACHMENT_COLUMNS = [
    "layer_id",
    "object_id",
    "global_id",
    "parent_global_id",
    "attachment_id",
    "attachment_global_id",
    "original_filename",
    "content_type",
    "size_bytes",
    "sha256",
    "crc32c",
    "path",
    "gcs_uri",
]


def now() -> str:
    return datetime.now(UTC).isoformat()


def encoded(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    ).encode()


def digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def local_lock(path: Path) -> Iterator[None]:
    """Use an OS lock, released on process exit, without an extra dependency."""
    with path.open("a+b") as handle:
        if path.stat().st_size == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def file_hashes(path: Path) -> dict:
    sha = hashlib.sha256()
    crc = google_crc32c.Checksum()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            size += len(chunk)
            sha.update(chunk)
            crc.update(chunk)
    return {
        "size_bytes": size,
        "sha256": sha.hexdigest(),
        "crc32c": base64.b64encode(crc.digest()).decode(),
    }


class ArchiveError(RuntimeError):
    """An incomplete or inconsistent archive must not be published as complete."""


class Source:
    """Read-only REST client with bounded retries and shared token renewal."""

    def __init__(self, service_url: str = SERVICE_URL) -> None:
        self.service_url = service_url.rstrip("/")
        self.portal = "https://www.arcgis.com"
        self.username = os.getenv("BMAPS_USERNAME")
        self.password = os.getenv("BMAPS_PASSWORD")
        self._token = os.getenv("ARCGIS_TOKEN")
        self._expires = float("inf") if self._token else 0
        self._lock = threading.Lock()
        self._local = threading.local()

    def session(self) -> requests.Session:
        if not hasattr(self._local, "session"):
            self._local.session = requests.Session()
            self._local.session.headers["Referer"] = self.portal
        return self._local.session

    def token(self, rejected: str | None = None) -> str:
        with self._lock:
            if self._token and self._expires > time.time() + 60:
                if rejected is None or rejected != self._token:
                    return self._token
            if not (self.username and self.password):
                raise ArchiveError(
                    "ArcGIS token unavailable/expired; configure BMAPS credentials"
                )
            for attempt in range(4):
                try:
                    response = self.session().post(
                        f"{self.portal}/sharing/rest/generateToken",
                        data={
                            "f": "json",
                            "username": self.username,
                            "password": self.password,
                            "referer": self.portal,
                            "expiration": 120,
                        },
                        timeout=(15, 60),
                    )
                    response.raise_for_status()
                    payload = response.json()
                    if "token" not in payload:
                        raise ArchiveError("ArcGIS authentication rejected")
                    self._token = payload["token"]
                    self._expires = (
                        payload.get("expires", (time.time() + 7200) * 1000) / 1000
                    )
                    return self._token
                except (requests.RequestException, ValueError):
                    if attempt == 3:
                        raise ArchiveError(
                            "ArcGIS authentication request failed"
                        ) from None
                    time.sleep(2**attempt)
        raise ArchiveError("ArcGIS authentication failed")

    def request(
        self, path: str = "", *, binary: bool = False, **values: Any
    ) -> dict | bytes:
        endpoint = f"{self.service_url}/{path}".rstrip("/")
        for attempt in range(4):
            token = self.token()
            try:
                if binary:
                    response = self.session().get(
                        endpoint, params={"token": token}, timeout=(15, 60)
                    )
                else:
                    response = self.session().post(
                        endpoint,
                        data={"f": "json", **values, "token": token},
                        timeout=(15, 60),
                    )
                payload = None
                if not binary or "json" in response.headers.get("Content-Type", ""):
                    payload = response.json()
                error = payload.get("error", {}) if isinstance(payload, dict) else {}
                code = error.get("code", response.status_code)
                if code in (498, 499):
                    self.token(rejected=token)
                    continue
                if code in (429, 500, 502, 503, 504):
                    raise requests.ConnectionError("Transient ArcGIS failure")
                if error or response.status_code >= 400:
                    raise ArchiveError(f"ArcGIS request rejected: {path}, code={code}")
                return response.content if binary else payload
            except (requests.RequestException, ValueError):
                if attempt == 3:
                    raise ArchiveError(
                        f"ArcGIS request failed after retries: {path}"
                    ) from None
                time.sleep(2**attempt)
        raise ArchiveError(f"ArcGIS token renewal exhausted: {path}")


def batches(values: list, size: int) -> Iterator[list]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def object_ids(source: Source, layer: dict) -> list[int]:
    endpoint = f"{layer['id']}/query"
    payload = source.request(endpoint, where="1=1", returnIdsOnly="true")
    if "objectIds" not in payload or payload.get("exceededTransferLimit"):
        raise ArchiveError(f"Incomplete object-ID inventory for layer {layer['id']}")
    ids = payload["objectIds"] or []
    count = source.request(endpoint, where="1=1", returnCountOnly="true")["count"]
    if len(ids) != len(set(ids)) or len(ids) != count:
        raise ArchiveError(f"Object-ID/count mismatch for layer {layer['id']}")
    return sorted(ids)


def attachment_inventory(source: Source, layer: dict, ids: list[int]) -> list[dict]:
    if not layer.get("hasAttachments"):
        return []
    result = []
    seen = set()
    page_size = min(1000, layer.get("maxRecordCount", 1000))
    for group in batches(ids, min(500, page_size)):
        offset = 0
        while True:
            payload = source.request(
                f"{layer['id']}/queryAttachments",
                objectIds=",".join(map(str, group)),
                resultOffset=offset,
                resultRecordCount=page_size,
                returnMetadata="true",
                returnUrl="false",
            )
            if "attachmentGroups" not in payload:
                raise ArchiveError("Missing attachment inventory")
            batch = []
            for parent in payload["attachmentGroups"]:
                oid = parent["parentObjectId"]
                if oid not in group:
                    raise ArchiveError("Attachment returned for an unexpected record")
                for attachment in parent.get("attachmentInfos", []):
                    key = (oid, attachment["id"])
                    if key in seen:
                        raise ArchiveError(
                            "Duplicate attachment in paginated inventory"
                        )
                    seen.add(key)
                    batch.append(
                        {
                            "object_id": oid,
                            "record_global_id": parent.get("parentGlobalId"),
                            "info": attachment,
                        }
                    )
            result.extend(batch)
            if not payload.get("exceededTransferLimit"):
                break
            if not batch:
                raise ArchiveError("Empty truncated attachment page")
            offset += len(batch)
    return sorted(result, key=lambda item: (item["object_id"], item["info"]["id"]))


def inventory(source: Source) -> dict:
    service = source.request()
    layers = []
    discovered = service.get("layers", []) + service.get("tables", [])
    if not discovered or len({item["id"] for item in discovered}) != len(discovered):
        raise ArchiveError("Missing or duplicate service layers")
    for item in sorted(discovered, key=lambda item: item["id"]):
        layer = source.request(str(item["id"]))
        ids = object_ids(source, layer)
        attachments = attachment_inventory(source, layer, ids)
        layers.append({"metadata": layer, "ids": ids, "attachments": attachments})
    return {"service": service, "layers": layers}


def source_signature(snapshot: dict) -> str:
    return digest(
        {
            "service_layers": snapshot["service"].get("layers", []),
            "service_tables": snapshot["service"].get("tables", []),
            "layers": [
                {
                    "id": layer["metadata"]["id"],
                    "ids": layer["ids"],
                    "metadata": {
                        key: layer["metadata"].get(key)
                        for key in (
                            "editingInfo",
                            "fields",
                            "relationships",
                            "geometryType",
                            "extent",
                            "hasAttachments",
                            "attachmentProperties",
                        )
                    },
                    "attachments": layer["attachments"],
                }
                for layer in snapshot["layers"]
            ],
        }
    )


def query_records(source: Source, layer: dict, ids: list[int]) -> dict:
    oid_field = layer["objectIdField"]
    features = []
    metadata = {}
    for group in batches(ids, min(500, layer.get("maxRecordCount", 1000))):
        payload = source.request(
            f"{layer['id']}/query",
            objectIds=",".join(map(str, group)),
            outFields="*",
            returnGeometry="true",
            returnZ="true",
            returnM="true",
        )
        batch = payload.get("features", [])
        returned = [feature["attributes"][oid_field] for feature in batch]
        if payload.get("exceededTransferLimit") or sorted(returned) != group:
            raise ArchiveError(f"Incomplete record batch for layer {layer['id']}")
        if not metadata:
            metadata = {
                key: value
                for key, value in payload.items()
                if key not in ("features", "exceededTransferLimit")
            }
        features.extend(batch)
    metadata.setdefault("fields", layer.get("fields", []))
    metadata.setdefault("objectIdFieldName", oid_field)
    metadata.setdefault("geometryType", layer.get("geometryType"))
    metadata.setdefault(
        "spatialReference", (layer.get("extent") or {}).get("spatialReference")
    )
    metadata["features"] = sorted(features, key=lambda f: f["attributes"][oid_field])
    return metadata


def csv_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list, bool)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    expected = [{key: csv_value(row.get(key)) for key in columns} for row in rows]
    writer.writerows(expected)
    data = buffer.getvalue()
    if list(csv.DictReader(io.StringIO(data, newline=""))) != expected:
        raise ArchiveError(f"CSV round-trip mismatch: {path.name}")
    write_atomic(path, data.encode("utf-8"))


def export_table(path: Path, layer: dict, payload: dict) -> None:
    columns = [field["name"] for field in payload["fields"]]
    for feature in payload["features"]:
        for field in feature["attributes"]:
            if field not in columns:
                columns.append(field)
    derived = [
        "_geometry_x",
        "_geometry_y",
        "_geometry_z",
        "_geometry_m",
        "_spatial_reference",
    ]
    is_point = layer.get("geometryType") == "esriGeometryPoint"
    if is_point and set(derived) & set(columns):
        raise ArchiveError("Derived coordinate column conflicts with a source field")
    rows = []
    for feature in payload["features"]:
        row = dict(feature["attributes"])
        if is_point:
            geometry = feature.get("geometry") or {}
            row.update({f"_geometry_{axis}": geometry.get(axis) for axis in "xyzm"})
            row["_spatial_reference"] = geometry.get(
                "spatialReference", payload.get("spatialReference")
            )
        rows.append(row)
    write_csv(path, columns + (derived if is_point else []), rows)


def validate_attachment(data: bytes, info: dict) -> None:
    if len(data) != info["size"]:
        raise ArchiveError("Attachment byte count differs from source metadata")
    if info.get("contentType", "").startswith("image/"):
        try:
            with Image.open(io.BytesIO(data)) as photo:
                photo.verify()
            with Image.open(io.BytesIO(data)) as photo:
                photo.load()
        except (OSError, ValueError, SyntaxError):
            raise ArchiveError("Image attachment failed integrity validation") from None


def download_photo(
    source: Source, root: Path, layer: dict, item: dict, stamp: str
) -> dict:
    info = item["info"]
    lid, oid, aid = layer["id"], item["object_id"], info["id"]
    suffix = Path(info.get("name", "")).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
        suffix = mimetypes.guess_extension(info.get("contentType", "")) or ".bin"
    relative = f"photos/{lid}/{oid}/{aid}{suffix}"
    path = root / relative
    checkpoint = root / ".checkpoints" / f"{lid}_{oid}_{aid}.json"
    fingerprint = digest({"source": source.service_url, "stamp": stamp, "item": item})
    if path.is_file() and checkpoint.is_file():
        previous = json.loads(checkpoint.read_text(encoding="utf-8"))
        if (
            previous["fingerprint"] == fingerprint
            and file_hashes(path) == previous["hashes"]
        ):
            return {"path": relative, **previous["hashes"]}
    for attempt in range(3):
        data = source.request(f"{lid}/{oid}/attachments/{aid}", binary=True)
        try:
            validate_attachment(data, info)
            break
        except ArchiveError:
            if attempt == 2:
                raise
            time.sleep(2**attempt)
    write_atomic(path, data)
    hashes = file_hashes(path)
    write_atomic(checkpoint, encoded({"fingerprint": fingerprint, "hashes": hashes}))
    return {"path": relative, **hashes}


def normalized_guid(value: object) -> str:
    return str(value or "").strip().strip("{}").lower()


def capture(source: Source, root: Path, destination: str, workers: int = 8) -> dict:
    started = now()
    snapshot = inventory(source)
    stamp = source_signature(snapshot)
    files = []
    records = {}
    summary = []
    exceptions = {
        "records_without_attachments": [],
        "orphan_relationships": [],
        "missing_geometry": [],
        "duplicate_global_ids": [],
    }

    def save(relative: str, value: object) -> None:
        write_atomic(root / relative, encoded(value))
        files.append(relative)

    save("metadata/service.json", snapshot["service"])
    for entry in snapshot["layers"]:
        layer = entry["metadata"]
        lid = layer["id"]
        name = re.sub(r"[^A-Za-z0-9_-]", "_", layer["name"])
        stem = f"data/{lid}_{name}"
        payload = query_records(source, layer, entry["ids"])
        records[lid] = {
            f["attributes"][layer["objectIdField"]]: f for f in payload["features"]
        }
        save(f"metadata/{lid}.json", layer)
        save(f"metadata/{lid}_attachments.json", entry["attachments"])
        save(f"{stem}.json", payload)
        export_table(root / f"{stem}.csv", layer, payload)
        files.append(f"{stem}.csv")
        with_photos = {item["object_id"] for item in entry["attachments"]}
        if layer.get("hasAttachments"):
            exceptions["records_without_attachments"].extend(
                {"layer_id": lid, "object_id": oid}
                for oid in entry["ids"]
                if oid not in with_photos
            )
        seen_global = set()
        for oid, feature in records[lid].items():
            gid = normalized_guid(feature["attributes"].get(layer.get("globalIdField")))
            if gid and gid in seen_global:
                exceptions["duplicate_global_ids"].append(
                    {"layer_id": lid, "object_id": oid, "global_id": gid}
                )
            seen_global.add(gid)
            if layer.get("geometryType") and not feature.get("geometry"):
                exceptions["missing_geometry"].append(
                    {"layer_id": lid, "object_id": oid}
                )
        summary.append(
            {
                "layer_id": lid,
                "name": layer["name"],
                "record_count": len(entry["ids"]),
                "attachment_count": len(entry["attachments"]),
                "records_with_attachments": len(with_photos),
            }
        )
        print(
            f"Captured {layer['name']}: {len(entry['ids'])} records, "
            f"{len(entry['attachments'])} attachments",
            flush=True,
        )

    attachments = []
    for entry in snapshot["layers"]:
        layer = entry["metadata"]
        lid = layer["id"]
        parent_field = None
        for relationship in layer.get("relationships", []):
            if relationship.get("role") != "esriRelRoleDestination":
                continue
            parent_field = relationship["keyField"]
            related = relationship["relatedTableId"]
            parent_meta = next(
                e["metadata"]
                for e in snapshot["layers"]
                if e["metadata"]["id"] == related
            )
            origin = next(
                r for r in parent_meta["relationships"] if r["id"] == relationship["id"]
            )
            valid_parents = {
                normalized_guid(f["attributes"].get(origin["keyField"]))
                for f in records[related].values()
            }
            valid_parents.discard("")
            for oid, feature in records[lid].items():
                parent_id = feature["attributes"].get(parent_field)
                if normalized_guid(parent_id) not in valid_parents:
                    exceptions["orphan_relationships"].append(
                        {
                            "layer_id": lid,
                            "object_id": oid,
                            "parent_global_id": parent_id,
                        }
                    )

        def download(
            item: dict,
            layer: dict = layer,
            lid: int = lid,
            parent_field: str | None = parent_field,
        ) -> dict:
            result = download_photo(source, root, layer, item, stamp)
            attrs = records[lid][item["object_id"]]["attributes"]
            info = item["info"]
            return {
                "layer_id": lid,
                "object_id": item["object_id"],
                "global_id": attrs.get(layer.get("globalIdField")),
                "parent_global_id": attrs.get(parent_field),
                "attachment_id": info["id"],
                "attachment_global_id": info.get("globalId"),
                "original_filename": info.get("name"),
                "content_type": info.get("contentType"),
                **result,
                "gcs_uri": f"{destination}/{result['path']}",
            }

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for count, photo in enumerate(pool.map(download, entry["attachments"]), 1):
                attachments.append(photo)
                files.append(photo["path"])
                if count % 100 == 0 or count == len(entry["attachments"]):
                    print(
                        f"Verified local attachments: "
                        f"{count}/{len(entry['attachments'])}",
                        flush=True,
                    )
    save("attachments.json", attachments)
    write_csv(root / "attachments.csv", ATTACHMENT_COLUMNS, attachments)
    files.append("attachments.csv")
    save("metadata/exceptions.json", exceptions)
    save(
        "metadata/export_format.json",
        {
            "authoritative": (
                "JSON preserves API attribute types, nulls, native geometry, "
                "and epoch-millisecond dates."
            ),
            "csv": (
                "UTF-8, header row, LF records, RFC-style quoting. Null and empty "
                "string both appear blank; consult JSON to distinguish them. "
                "Dates retain source epoch milliseconds. Objects/arrays use "
                "compact JSON. No formulas or value transformations are added. "
                "Import identifiers and free text as text in spreadsheet applications."
            ),
            "geometry": (
                "Point CSV coordinates are native source coordinates; "
                "_spatial_reference stores their ArcGIS spatial reference. "
                "Other geometry types remain in JSON."
            ),
            "photos": (
                "Original bytes. Stable paths use layer/object/attachment IDs. "
                "Original names and relationships are in attachments.json/csv."
            ),
            "current_copy": (
                "Only files listed in a complete manifest constitute the current "
                "export. Unreferenced older files are retained."
            ),
        },
    )
    if source_signature(inventory(source)) != stamp:
        raise ArchiveError("Source changed during capture; rerun before publishing")
    manifest = {
        "format_version": 1,
        "run_id": str(uuid4()),
        "status": "captured",
        "service_url": source.service_url,
        "destination": destination,
        "capture_started_at": started,
        "capture_completed_at": now(),
        "source_signature": stamp,
        "layers": summary,
        "attachment_count": len(attachments),
        "attachment_bytes": sum(a["size_bytes"] for a in attachments),
        "exception_counts": {key: len(value) for key, value in exceptions.items()},
        "files": [
            {"path": relative, **file_hashes(root / relative)}
            for relative in sorted(files)
        ],
    }
    write_atomic(root / "capture_manifest.json", encoded(manifest))
    return manifest


class Publisher:
    """Generation-conditional uploads; only a fully verified run is complete."""

    def __init__(self, destination: str, client: storage.Client | None = None) -> None:
        if not destination.startswith("gs://"):
            raise ValueError("Destination must be a gs:// bucket prefix")
        bucket, separator, prefix = destination[5:].partition("/")
        if not bucket or not separator or not prefix.strip("/"):
            raise ValueError("An explicit nonempty bucket prefix is required")
        self.client = client or storage.Client()
        self.bucket = self.client.bucket(bucket)
        self.prefix = prefix.strip("/")
        self.destination = f"gs://{bucket}/{self.prefix}"

    def blob(self, relative: str) -> storage.Blob:
        return self.bucket.blob(f"{self.prefix}/{relative}")

    @staticmethod
    def generation(blob: storage.Blob) -> int:
        try:
            blob.reload(timeout=60)
            return int(blob.generation)
        except NotFound:
            return 0

    def upload(self, root: Path, item: dict) -> dict:
        path = root / item["path"]
        if file_hashes(path) != {
            key: item[key] for key in ("size_bytes", "sha256", "crc32c")
        }:
            raise ArchiveError(f"Local archive changed: {item['path']}")
        blob = self.blob(item["path"])
        generation = self.generation(blob)
        unchanged = (
            generation
            and blob.size == item["size_bytes"]
            and blob.crc32c == item["crc32c"]
        )
        if not unchanged:
            blob.metadata = {"sha256": item["sha256"]}
            blob.upload_from_filename(
                str(path),
                content_type=mimetypes.guess_type(path.name)[0]
                or "application/octet-stream",
                if_generation_match=generation,
                checksum="crc32c",
                timeout=120,
            )
        blob.reload(timeout=60)
        if blob.size != item["size_bytes"] or blob.crc32c != item["crc32c"]:
            raise ArchiveError(f"Cloud checksum mismatch: {item['path']}")
        return {
            **item,
            "gcs_uri": f"{self.destination}/{item['path']}",
            "generation": str(blob.generation),
            "upload": "unchanged" if unchanged else "uploaded",
        }

    def publish(self, root: Path, manifest: dict, workers: int = 8) -> dict:
        if manifest["destination"] != self.destination:
            raise ArchiveError(
                "Capture destination does not match publication destination"
            )
        marker = self.blob("manifest.json")
        generation = self.generation(marker)
        progress = {**manifest, "status": "in_progress", "upload_started_at": now()}
        marker.upload_from_string(
            encoded(progress),
            content_type="application/json",
            if_generation_match=generation,
            checksum="crc32c",
            timeout=120,
        )
        marker_generation = int(marker.generation)
        write_atomic(root / "manifest.json", encoded(progress))
        results = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for count, result in enumerate(
                pool.map(lambda item: self.upload(root, item), manifest["files"]), 1
            ):
                results.append(result)
                if count % 100 == 0 or count == len(manifest["files"]):
                    print(
                        f"Verified cloud objects: {count}/{len(manifest['files'])}",
                        flush=True,
                    )
        # A fresh listing independently verifies every current object before committing.
        current = {
            blob.name: blob
            for blob in self.client.list_blobs(
                self.bucket, prefix=f"{self.prefix}/", timeout=60
            )
        }
        for item in results:
            blob = current.get(f"{self.prefix}/{item['path']}")
            if (
                blob is None
                or str(blob.generation) != item["generation"]
                or blob.size != item["size_bytes"]
                or blob.crc32c != item["crc32c"]
            ):
                raise ArchiveError(f"Final cloud verification failed: {item['path']}")
        completed = {
            **progress,
            "status": "complete",
            "upload_completed_at": now(),
            "files": results,
        }
        payload = encoded(completed)
        marker.upload_from_string(
            payload,
            content_type="application/json",
            if_generation_match=marker_generation,
            checksum="crc32c",
            timeout=120,
        )
        if (
            marker.download_as_bytes(
                if_generation_match=int(marker.generation), timeout=60
            )
            != payload
        ):
            raise ArchiveError("Remote completion manifest failed verification")
        write_atomic(root / "manifest.json", payload)
        return completed
