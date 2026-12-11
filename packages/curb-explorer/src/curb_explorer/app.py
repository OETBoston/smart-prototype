"""FastAPI app: JSON API for the explorer, plus the built frontend when present."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import queries
from .images import read_gcs_object, resolve_image
from .settings import Settings

app = FastAPI(title="Curb Explorer")
app.add_middleware(GZipMiddleware, minimum_size=1024)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()


def _zone_source(settings: Settings) -> str:
    """Label of the zone source; the browser cache is dropped when it changes."""
    if settings.local_data_dir:
        return f"file:{settings.local_data_dir.resolve().as_posix()}"
    return settings.api_db_schema


def _read_local(settings: Settings, name: str) -> object:
    assert settings.local_data_dir is not None
    with open(settings.local_data_dir / name, encoding="utf-8") as f:
        return json.load(f)


@app.get("/api/config")
def config(settings: Settings = Depends(get_settings)):
    return {
        "api_db_schema": _zone_source(settings),
        "staging_db_schema": settings.staging_db_schema,
        "sign_reader_job_ids": list(settings.sign_reader_job_ids),
        "mapbox_token": settings.mapbox_token,
    }


# Zones/policies change only when the pipeline publishes, so keep them in memory and
# re-query the database only on request (?refresh=true) or after a restart.
_memo: dict[str, object] = {}


@app.get("/api/zones")
def zones(refresh: bool = False, settings: Settings = Depends(get_settings)):
    if refresh or "zones" not in _memo:
        _memo["zones"] = (
            _read_local(settings, "zones.json")
            if settings.local_data_dir
            else queries.fetch_zones(settings)
        )
    return _memo["zones"]


@app.get("/api/policies")
def policies(refresh: bool = False, settings: Settings = Depends(get_settings)):
    if refresh or "policies" not in _memo:
        _memo["policies"] = (
            _read_local(settings, "policies.json")
            if settings.local_data_dir
            else queries.fetch_policies(settings)
        )
    return _memo["policies"]


@app.get("/api/sign-reader-jobs")
def sign_reader_jobs(settings: Settings = Depends(get_settings)):
    return queries.fetch_sign_reader_jobs(settings)


@app.get("/api/assets")
def assets(
    bbox: str | None = Query(None, description="west,south,east,north"),
    job_ids: str | None = Query(None, description="comma-separated sign_reader job ids"),
    settings: Settings = Depends(get_settings),
):
    parsed_bbox = None
    if bbox:
        try:
            w, s, e, n = (float(v) for v in bbox.split(","))
        except ValueError:
            raise HTTPException(422, "bbox must be 'west,south,east,north'")
        parsed_bbox = (w, s, e, n)
    jobs = [j for j in (job_ids or "").split(",") if j] or list(
        settings.sign_reader_job_ids
    )
    try:
        jobs = [str(UUID(j)) for j in jobs]
    except ValueError:
        raise HTTPException(422, "job_ids must be UUIDs")
    return queries.fetch_assets(settings, parsed_bbox, jobs or None)


class ImageUrlRequest(BaseModel):
    image_ids: list[str] = Field(max_length=50)


@app.post("/api/images/urls")
def image_urls(req: ImageUrlRequest, settings: Settings = Depends(get_settings)):
    """Resolve image ids to short-lived URLs. Only ids found in `images` are signed."""
    try:
        ids = [str(UUID(i)) for i in req.image_ids]
    except ValueError:
        raise HTTPException(422, "image_ids must be UUIDs")
    uris = queries.fetch_image_uris(settings, ids)
    return {
        i: resolve_image(settings, uris[i], i) if i in uris else {"unavailable": "Unknown image"}
        for i in req.image_ids
    }


@app.get("/api/images/{image_id}/content")
def image_content(image_id: str, settings: Settings = Depends(get_settings)):
    """Stream a gs:// image through the backend (fallback when URLs can't be signed)."""
    try:
        iid = str(UUID(image_id))
    except ValueError:
        raise HTTPException(422, "image_id must be a UUID") from None
    uri = queries.fetch_image_uris(settings, [iid]).get(iid)
    if not uri or not uri.startswith("gs://"):
        raise HTTPException(404, "Image not available")
    try:
        data, content_type = read_gcs_object(settings, uri)
    except Exception as exc:
        raise HTTPException(502, f"Could not read image from GCS: {exc}") from None
    return Response(
        data,
        media_type=content_type or "image/jpeg",
        headers={"Cache-Control": "private, max-age=600"},
    )


_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"
if _DIST.is_dir():
    app.mount("/assets", StaticFiles(directory=_DIST / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        candidate = (_DIST / path).resolve()
        if path and candidate.is_file() and _DIST in candidate.parents:
            return FileResponse(candidate)
        return FileResponse(_DIST / "index.html")
