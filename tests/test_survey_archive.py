"""Archive completeness, byte integrity, retries, and publication failure behavior."""

import base64
import copy
import csv
import io
import json
from pathlib import Path
from types import SimpleNamespace

import google_crc32c
import pytest
import requests
from google.api_core.exceptions import NotFound, PreconditionFailed
from PIL import Image

from smart_prototype import survey_archive as archive


def jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (3, 3), "red").save(buffer, format="JPEG")
    return buffer.getvalue()


def test_local_lock_prevents_overlap_and_releases(tmp_path: Path) -> None:
    path = tmp_path / ".archive.lock"
    with archive.local_lock(path):
        with pytest.raises(OSError), archive.local_lock(path):
            pytest.fail("Concurrent local capture unexpectedly acquired the lock")
    with archive.local_lock(path):
        assert path.exists()


class FakeSource:
    service_url = "https://example.test/FeatureServer"

    def __init__(self, count: int = 1003) -> None:
        self.count = count
        self.photo = jpeg()
        self.downloads = 0
        self.truncate = False
        self.change = False
        self.inventories = 0
        self.attachments = [
            {
                "object_id": 1,
                "record_global_id": "s1",
                "info": {
                    "id": aid,
                    "globalId": f"a{aid}",
                    "name": "same.jpg",
                    "contentType": "image/jpeg",
                    "size": len(self.photo),
                },
            }
            for aid in range(1, 4)
        ]

    def metadata(self, lid: int) -> dict:
        relation = {
            "id": 1,
            "relatedTableId": 1 - lid,
            "role": "esriRelRoleOrigin" if lid == 0 else "esriRelRoleDestination",
            "keyField": "globalid" if lid == 0 else "parentglobalid",
        }
        fields = ["objectid", "globalid", "note"] + (["parentglobalid"] if lid else [])
        return {
            "id": lid,
            "name": "Form_2" if lid == 0 else "sign_repeat",
            "objectIdField": "objectid",
            "globalIdField": "globalid",
            "fields": [{"name": name} for name in fields],
            "relationships": [relation],
            "geometryType": None if lid else "esriGeometryPoint",
            "extent": {"spatialReference": {"wkid": 4326}},
            "hasAttachments": bool(lid),
            "maxRecordCount": 2 if lid else 1000,
            "editingInfo": {"lastEditDate": self.inventories if self.change else 1},
        }

    def request(self, path: str = "", **kwargs: object) -> dict | bytes:
        if not path:
            self.inventories += 1
            return {"layers": [{"id": 0}], "tables": [{"id": 1}]}
        pieces = path.split("/")
        lid = int(pieces[0])
        if len(pieces) == 1:
            return self.metadata(lid)
        if kwargs.get("binary"):
            self.downloads += 1
            return self.photo
        ids = list(range(1, self.count + 1)) if lid == 0 else [1, 2, 3]
        if pieces[-1] == "queryAttachments":
            group = {int(value) for value in str(kwargs["objectIds"]).split(",")}
            matches = [item for item in self.attachments if item["object_id"] in group]
            offset = int(kwargs["resultOffset"])
            page = matches[offset : offset + int(kwargs["resultRecordCount"])]
            return {
                "exceededTransferLimit": offset + len(page) < len(matches),
                "attachmentGroups": [
                    {
                        "parentObjectId": item["object_id"],
                        "parentGlobalId": item["record_global_id"],
                        "attachmentInfos": [item["info"]],
                    }
                    for item in page
                ],
            }
        if kwargs.get("returnIdsOnly"):
            return {"objectIds": ids}
        if kwargs.get("returnCountOnly"):
            return {"count": len(ids)}
        selected = [int(value) for value in str(kwargs["objectIds"]).split(",")]
        features = []
        for oid in selected:
            attrs = {
                "objectid": oid,
                "globalid": f"s{oid}" if lid else f"p{oid}",
                "note": 'comma, quote" and\nnewline é' if oid == 1 else None,
            }
            if lid:
                attrs["parentglobalid"] = "missing" if oid == 3 else f"p{oid}"
            features.append(
                {
                    "attributes": attrs,
                    **({"geometry": {"x": oid, "y": 42}} if lid == 0 else {}),
                }
            )
        return {
            "features": features[:-1] if self.truncate else features,
            "fields": self.metadata(lid)["fields"],
            "spatialReference": {"wkid": 4326},
        }


def test_capture_all_records_photos_csv_and_source_exceptions(tmp_path: Path) -> None:
    source = FakeSource()
    manifest = archive.capture(source, tmp_path, archive.DESTINATION, workers=2)
    assert [layer["record_count"] for layer in manifest["layers"]] == [1003, 3]
    assert manifest["attachment_count"] == 3
    assert manifest["exception_counts"]["records_without_attachments"] == 2
    assert manifest["exception_counts"]["orphan_relationships"] == 1
    photos = json.loads((tmp_path / "attachments.json").read_text())
    assert len({photo["path"] for photo in photos}) == 3
    assert {photo["original_filename"] for photo in photos} == {"same.jpg"}
    assert all(
        (tmp_path / photo["path"]).read_bytes() == source.photo for photo in photos
    )
    with (tmp_path / "data/0_Form_2.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1003
    assert rows[0]["note"] == 'comma, quote" and\nnewline é'
    assert rows[1]["note"] == ""
    assert rows[0]["_geometry_x"] == "1"
    assert json.loads(rows[0]["_spatial_reference"]) == {"wkid": 4326}
    raw = json.loads((tmp_path / "data/0_Form_2.json").read_text())
    assert raw["features"][1]["attributes"]["note"] is None


def test_missing_record_aborts_capture(tmp_path: Path) -> None:
    source = FakeSource(3)
    source.truncate = True
    with pytest.raises(archive.ArchiveError, match="Incomplete record batch"):
        archive.capture(source, tmp_path, archive.DESTINATION)
    assert not (tmp_path / "capture_manifest.json").exists()


def test_source_changes_prevent_publication(tmp_path: Path) -> None:
    source = FakeSource(3)
    source.change = True
    with pytest.raises(archive.ArchiveError, match="Source changed"):
        archive.capture(source, tmp_path, archive.DESTINATION)


def test_checkpoints_resume_and_replace_corrupted_local_photo(tmp_path: Path) -> None:
    source = FakeSource(3)
    archive.capture(source, tmp_path, archive.DESTINATION)
    assert source.downloads == 3
    archive.capture(source, tmp_path, archive.DESTINATION)
    assert source.downloads == 3
    (tmp_path / "photos/1/1/1.jpg").write_bytes(b"corrupt")
    archive.capture(source, tmp_path, archive.DESTINATION)
    assert source.downloads == 4


def test_interrupted_capture_resumes_completed_checkpoint(tmp_path: Path) -> None:
    source = FakeSource(3)
    photo = archive.download_photo(
        source, tmp_path, source.metadata(1), source.attachments[0], "stamp"
    )
    assert source.downloads == 1
    # Simulate an interrupted subsequent download; no checkpoint is published for it.
    original = source.request

    def interrupted(*args: object, **kwargs: object) -> object:
        raise requests.ConnectionError("interrupted")

    source.request = interrupted
    with pytest.raises(requests.ConnectionError):
        archive.download_photo(
            source, tmp_path, source.metadata(1), source.attachments[1], "stamp"
        )
    source.request = original
    archive.download_photo(
        source, tmp_path, source.metadata(1), source.attachments[0], "stamp"
    )
    assert source.downloads == 1
    assert (tmp_path / photo["path"]).is_file()


@pytest.mark.parametrize("bad_bytes", [b"truncated", b"not an image"])
def test_corrupt_download_has_no_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_bytes: bytes
) -> None:
    source = FakeSource(3)
    source.photo = bad_bytes
    item = copy.deepcopy(source.attachments[0])
    if bad_bytes == b"not an image":
        item["info"]["size"] = len(bad_bytes)
    monkeypatch.setattr(archive.time, "sleep", lambda _: None)
    with pytest.raises(archive.ArchiveError):
        archive.download_photo(source, tmp_path, source.metadata(1), item, "stamp")
    assert source.downloads == 3
    assert not (tmp_path / ".checkpoints/1_1_1.json").exists()


def test_attachment_pagination_rejects_duplicate_page() -> None:
    source = FakeSource(3)
    original = source.request

    def repeated(path: str = "", **kwargs: object) -> object:
        if path.endswith("queryAttachments"):
            kwargs["resultOffset"] = 0
        return original(path, **kwargs)

    source.request = repeated
    with pytest.raises(archive.ArchiveError, match="Duplicate attachment"):
        archive.attachment_inventory(source, source.metadata(1), [1, 2, 3])


def response(payload: dict, status: int = 200) -> SimpleNamespace:
    return SimpleNamespace(
        status_code=status,
        headers={"Content-Type": "application/json"},
        json=lambda: payload,
        raise_for_status=lambda: None,
    )


def test_expired_token_renews_and_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    source = archive.Source()
    source.username, source.password = "test", "private-password"
    source._token, source._expires = "old-token", float("inf")
    calls = []

    def post(url: str, data: dict, **kwargs: object) -> SimpleNamespace:
        calls.append(url)
        if url.endswith("generateToken"):
            return response({"token": "new-token", "expires": 9999999999999})
        if data["token"] == "old-token":
            return response({"error": {"code": 498}})
        return response({"count": 3})

    monkeypatch.setattr(source, "session", lambda: SimpleNamespace(post=post))
    assert source.request("0/query", returnCountOnly="true") == {"count": 3}
    assert len(calls) == 3


def test_network_retry_is_bounded_and_redacts_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = archive.Source()
    source._token, source._expires = "private-token", float("inf")
    calls = []

    def fail(*args: object, **kwargs: object) -> None:
        calls.append(1)
        raise requests.ConnectionError("https://example.test?token=private-token")

    monkeypatch.setattr(source, "session", lambda: SimpleNamespace(post=fail))
    monkeypatch.setattr(archive.time, "sleep", lambda _: None)
    with pytest.raises(archive.ArchiveError) as caught:
        source.request("0/query")
    assert len(calls) == 4
    assert "private-token" not in str(caught.value)


class FakeBlob:
    def __init__(self, client: "FakeCloud", name: str) -> None:
        self.client, self.name, self.metadata = client, name, {}

    def reload(self, **kwargs: object) -> None:
        if self.name not in self.client.objects:
            raise NotFound("missing")
        value = self.client.objects[self.name]
        self.generation = value["generation"]
        self.size = len(value["data"])
        self.crc32c = value["crc32c"]

    def upload_from_string(
        self, data: bytes, if_generation_match: int, **kwargs: object
    ) -> None:
        previous = self.client.objects.get(self.name, {"generation": 0})
        if previous["generation"] != if_generation_match:
            raise PreconditionFailed("changed")
        self.client.generation += 1
        self.client.objects[self.name] = {
            "data": data,
            "generation": self.client.generation,
            "crc32c": base64.b64encode(google_crc32c.Checksum(data).digest()).decode(),
        }
        self.client.writes.append(self.name)
        self.reload()

    def upload_from_filename(self, filename: str, **kwargs: object) -> None:
        if self.client.fail_upload:
            raise RuntimeError("interrupted upload")
        data = Path(filename).read_bytes()
        if self.client.corrupt:
            data += b"corrupt"
        self.upload_from_string(data, **kwargs)

    def download_as_bytes(self, if_generation_match: int, **kwargs: object) -> bytes:
        self.reload()
        assert int(self.generation) == if_generation_match
        return self.client.objects[self.name]["data"]


class FakeCloud:
    def __init__(self) -> None:
        self.objects = {}
        self.generation = 0
        self.writes = []
        self.corrupt = False
        self.fail_upload = False

    def bucket(self, name: str) -> "FakeCloud":
        return self

    def blob(self, name: str) -> FakeBlob:
        return FakeBlob(self, name)

    def list_blobs(
        self, bucket: object, prefix: str, **kwargs: object
    ) -> list[FakeBlob]:
        results = []
        for name in self.objects:
            if name.startswith(prefix):
                blob = self.blob(name)
                blob.reload()
                results.append(blob)
        return results


def local_manifest(root: Path) -> dict:
    (root / "sample.json").write_bytes(b'{"ok":true}\n')
    return {
        "status": "captured",
        "run_id": "test-run",
        "destination": archive.DESTINATION,
        "files": [{"path": "sample.json", **archive.file_hashes(root / "sample.json")}],
    }


def test_publish_verify_and_rerun_skip_identical(tmp_path: Path) -> None:
    client = FakeCloud()
    publisher = archive.Publisher(archive.DESTINATION, client)
    manifest = local_manifest(tmp_path)
    completed = publisher.publish(tmp_path, manifest)
    assert completed["status"] == "complete"
    assert completed["files"][0]["generation"]
    assert (
        json.loads(client.objects["survey123/manifest.json"]["data"])["status"]
        == "complete"
    )
    client.writes.clear()
    repeated = publisher.publish(tmp_path, manifest)
    assert repeated["files"][0]["upload"] == "unchanged"
    assert client.writes == ["survey123/manifest.json", "survey123/manifest.json"]


@pytest.mark.parametrize("failure", ["corrupt", "fail_upload"])
def test_failed_publication_remains_incomplete(tmp_path: Path, failure: str) -> None:
    client = FakeCloud()
    setattr(client, failure, True)
    publisher = archive.Publisher(archive.DESTINATION, client)
    with pytest.raises((archive.ArchiveError, RuntimeError)):
        publisher.publish(tmp_path, local_manifest(tmp_path))
    assert (
        json.loads(client.objects["survey123/manifest.json"]["data"])["status"]
        == "in_progress"
    )
    setattr(client, failure, False)
    assert publisher.publish(tmp_path, local_manifest(tmp_path))["status"] == "complete"


def test_changed_local_file_is_not_uploaded(tmp_path: Path) -> None:
    manifest = local_manifest(tmp_path)
    (tmp_path / "sample.json").write_bytes(b"tampered")
    client = FakeCloud()
    with pytest.raises(archive.ArchiveError, match="Local archive changed"):
        archive.Publisher(archive.DESTINATION, client).publish(tmp_path, manifest)
    assert "survey123/sample.json" not in client.objects
