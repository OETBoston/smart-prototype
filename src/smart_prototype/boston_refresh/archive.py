"""Original photos on a specified drive or in Google Cloud Storage."""

import base64
import hashlib
import shutil
import threading
from pathlib import Path
from uuid import uuid4

_clients = threading.local()


def cloud_client() -> object:
    from google.cloud import storage

    if not hasattr(_clients, "client"):
        _clients.client = storage.Client()
    return _clients.client


def put_photo(data: bytes, directory: Path, archive: str | None) -> dict:
    sha = hashlib.sha256(data).hexdigest()
    relative = f"photos/{sha}"
    if archive and archive.startswith("gs://"):
        from google.api_core.exceptions import PreconditionFailed

        bucket, _, prefix = archive[5:].partition("/")
        client = cloud_client()
        blob = client.bucket(bucket).blob(
            f"{prefix.rstrip('/')}/{relative}".lstrip("/")
        )
        try:
            blob.upload_from_string(data, if_generation_match=0, timeout=120)
        except PreconditionFailed:
            blob.reload(timeout=30)
        expected = base64.b64encode(
            hashlib.md5(data, usedforsecurity=False).digest()
        ).decode()
        if blob.md5_hash != expected:
            raise ValueError("Cloud archive hash mismatch")
        return {
            "sha256": sha,
            "path": relative,
            "archive_uri": f"gs://{bucket}/{blob.name}",
            "archive_generation": str(blob.generation),
        }
    root = Path(archive) if archive else directory
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() != sha:
            raise ValueError("Photo archive hash mismatch")
    else:
        if shutil.disk_usage(root).free < len(data) + 5 * 1024**3:
            raise RuntimeError("Attachment capture stopped: less than 5 GiB free")
        temp = path.with_name(f".{uuid4().hex[:12]}.tmp")
        temp.write_bytes(data)
        temp.replace(path)
    return {
        "sha256": sha,
        "path": relative,
        **({"archive_uri": str(path.resolve())} if archive else {}),
    }


def read_photo(photo: dict, directory: Path) -> bytes:
    uri = photo.get("archive_uri")
    if uri and uri.startswith("gs://"):
        bucket, _, key = uri[5:].partition("/")
        generation = int(photo["archive_generation"])
        data = (
            cloud_client()
            .bucket(bucket)
            .blob(key, generation=generation)
            .download_as_bytes(timeout=120)
        )
    else:
        data = (Path(uri) if uri else directory / photo["path"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != photo["sha256"]:
        raise ValueError("Frozen photo bytes changed")
    return data
