"""Turn stored image URIs into browser-loadable URLs."""

from __future__ import annotations

from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

import boto3
from botocore.config import Config

from .settings import Settings


@lru_cache(maxsize=1)
def _s3_client(region: str | None):
    return boto3.client(
        "s3", region_name=region, config=Config(signature_version="s3v4")
    )


@lru_cache(maxsize=1)
def _gcs_client(token_path: str | None):
    from google.cloud import storage

    # A service-account key file is needed to sign URLs (same GCS_TOKEN_PATH the
    # pipeline uses); otherwise fall back to application default credentials.
    if token_path and Path(token_path).is_file():
        return storage.Client.from_service_account_json(token_path)
    return storage.Client()


def resolve_image(settings: Settings, uri: str, image_id: str) -> dict:
    """Return {"url": ...} when the image can be shown, else {"unavailable": reason}."""
    parsed = urlparse(uri)
    scheme = parsed.scheme.lower()
    if scheme == "s3":
        key = parsed.path.lstrip("/")
        try:
            url = _s3_client(settings.aws_region).generate_presigned_url(
                "get_object",
                Params={"Bucket": parsed.netloc, "Key": key},
                ExpiresIn=settings.presign_expires_seconds,
            )
        except Exception as exc:  # missing credentials etc.
            return {"unavailable": f"Could not sign S3 URL: {exc}"}
        return {"url": url}
    if scheme in ("http", "https"):
        return {"url": uri}
    if scheme == "gs":
        try:
            blob = _gcs_client(settings.gcs_token_path).bucket(parsed.netloc).blob(
                parsed.path.lstrip("/")
            )
            url = blob.generate_signed_url(
                version="v4",
                expiration=timedelta(seconds=settings.presign_expires_seconds),
                method="GET",
            )
        except Exception:
            # No private key available (e.g. gcloud user credentials): the backend
            # streams the object itself instead.
            return {"url": f"/api/images/{image_id}/content"}
        return {"url": url}
    return {
        "unavailable": "Image is stored at a local path and is not reachable "
        "from the browser."
    }


def read_gcs_object(settings: Settings, uri: str) -> tuple[bytes, str | None]:
    parsed = urlparse(uri)
    blob = _gcs_client(settings.gcs_token_path).bucket(parsed.netloc).blob(
        parsed.path.lstrip("/")
    )
    data = blob.download_as_bytes()
    return data, blob.content_type
