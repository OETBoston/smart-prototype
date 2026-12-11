"""Runtime configuration, read from environment variables (and the repo `.env`)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _ident(name: str, value: str) -> str:
    """Schema names are interpolated into SQL, so only allow plain identifiers."""
    if not _IDENT.match(value):
        raise ValueError(f"{name} must be a plain SQL identifier, got {value!r}")
    return value


def _find_repo_env() -> Path | None:
    for parent in Path(__file__).resolve().parents:
        if (parent / ".env").is_file():
            return parent / ".env"
    return None


@dataclass(frozen=True)
class Settings:
    db_host: str
    db_port: int
    db_user: str | None
    db_password: str | None
    db_sslmode: str | None
    # Final results (views vw_curb_zones / vw_curb_policies)
    api_db_name: str
    api_db_schema: str
    # Staging results (assets, signs, images, sign policies)
    staging_db_name: str
    staging_db_schema: str
    # Optional: restrict the asset layer to specific sign-reader jobs
    sign_reader_job_ids: tuple[str, ...] = field(default_factory=tuple)
    aws_region: str | None = None
    mapbox_token: str | None = None
    gcs_token_path: str | None = None
    presign_expires_seconds: int = 900
    # Optional: serve zones/policies from a directory holding zones.json and
    # policies.json (e.g. an in-memory pipeline run) instead of the final views.
    local_data_dir: Path | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        env_file = _find_repo_env()
        if env_file:
            load_dotenv(env_file, override=True)
        jobs = os.environ.get("SIGN_READER_JOB_IDS", "")
        api_db = os.environ.get("API_DB_NAME", "cds")
        return cls(
            db_host=os.environ.get("DB_HOST", "localhost"),
            db_port=int(os.environ.get("DB_PORT", "5432")),
            db_user=os.environ.get("DB_USER"),
            db_password=os.environ.get("DB_PASSWORD"),
            db_sslmode=os.environ.get("DB_SSLMODE") or None,
            api_db_name=api_db,
            api_db_schema=_ident(
                "API_DB_SCHEMA", os.environ.get("API_DB_SCHEMA", "chinatown_cds")
            ),
            staging_db_name=os.environ.get("STAGING_DB_NAME", api_db),
            staging_db_schema=_ident(
                "STAGING_DB_SCHEMA",
                os.environ.get("STAGING_DB_SCHEMA", "chinatown_cds"),
            ),
            sign_reader_job_ids=tuple(j.strip() for j in jobs.split(",") if j.strip()),
            aws_region=os.environ.get("AWS_REGION") or None,
            mapbox_token=os.environ.get("MAPBOX_TOKEN") or None,
            gcs_token_path=os.environ.get("GCS_TOKEN_PATH") or None,
            presign_expires_seconds=int(
                os.environ.get("PRESIGN_EXPIRES_SECONDS", "900")
            ),
            local_data_dir=(
                Path(os.environ["LOCAL_DATA_DIR"])
                if os.environ.get("LOCAL_DATA_DIR")
                else None
            ),
        )
