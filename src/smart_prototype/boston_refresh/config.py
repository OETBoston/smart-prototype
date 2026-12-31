"""Explicit run contracts; no implicit latest jobs or neighborhood defaults."""

from pathlib import Path
from typing import Literal
from uuid import UUID

import yaml
from curb_utils.ai_client import GeminiOptions
from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Support(StrictModel):
    schema_name: str = "staging"
    blockface_creator: UUID | None = None
    fire_hydrant: UUID | None = None
    bus_stop: UUID | None = None
    parking_meters: UUID | None = None

    def require_pins(self) -> None:
        if any(
            getattr(self, key) is None
            for key in (
                "blockface_creator",
                "fire_hydrant",
                "bus_stop",
                "parking_meters",
            )
        ):
            raise ValueError("Pin all four supporting jobs after the lineage audit")


class Cartegraph(StrictModel):
    ckan_resource_id: str | None = "82e683a0-b2bb-4caf-b34c-7a6cbeadba0e"
    dataset: str | None = None
    export_path: Path | None = None
    export_refreshed_at: str | None = None
    export_lineage: str | None = None
    freshness_column: str = "_last_updated_at"
    # The authoritative Airflow sign/attachment chain runs weekly on Sundays.
    max_age_hours: int = Field(192, gt=0)
    maximum_bytes_billed: int = Field(10_000_000_000, gt=0)


class Survey(StrictModel):
    service_url: str = (
        "https://services.arcgis.com/sFnw0xNflSi8J0uh/arcgis/rest/services/"
        "service_80d5dd0ee96e40f98b991a3234dabe00/FeatureServer"
    )
    portal_url: str = "https://www.arcgis.com"
    parent_layer_id: int = 0
    repeat_layer_id: int = 1


class RefreshConfig(StrictModel):
    run_id: str = Field(pattern=r"^[a-z0-9_]{1,38}$")
    run_directory: Path
    photo_archive: str | None = None
    model_budget_usd: float | None = Field(None, gt=0)
    database: Literal["cds"] = "cds"
    boundary_url: str = "https://gis.boston.gov/arcgis/rest/services/Planning/OpenData/MapServer/9/query"
    boundary_where: Literal["1=1"] = "1=1"
    support: Support = Field(default_factory=Support)
    cartegraph: Cartegraph = Field(default_factory=Cartegraph)
    survey: Survey = Field(default_factory=Survey)
    curb_cuts_enabled: bool = True
    cut_width_unit: Literal["feet"] = "feet"
    cut_point_meaning: Literal["midpoint"] = "midpoint"
    snap_tolerance_ft: float = Field(30, gt=0, le=30)
    concurrency: int = Field(8, ge=1, le=50)
    max_retries: int = Field(3, ge=0, le=8)
    recover_images: bool = False
    quality_gate_required: bool = False
    screen_model: GeminiOptions = Field(
        default_factory=lambda: GeminiOptions(
            model="gemini-3.8-flash",
            thinking_level="LOW",
            media_resolution="MEDIA_RESOLUTION_HIGH",
            max_output_tokens=2048,
        )
    )
    reader_model: GeminiOptions = Field(
        default_factory=lambda: GeminiOptions(
            model="gemini-3.8-flash",
            thinking_level="LOW",
            media_resolution="MEDIA_RESOLUTION_HIGH",
            max_output_tokens=16384,
        )
    )

    @property
    def processing_schema(self) -> str:
        return f"boston_processing_{self.run_id}"

    @property
    def review_schema(self) -> str:
        return f"boston_review_cds_{self.run_id}"

    @model_validator(mode="after")
    def paths(self) -> "RefreshConfig":
        # Never allow a config to turn isolated review materialization into a
        # production refresh or write its evidence outside the project.
        root = Path(__file__).resolve().parents[3]
        directory = (root / self.run_directory).resolve()
        if not directory.is_relative_to(root) or directory == root:
            raise ValueError("Run directory must be a child of the project directory")
        self.run_directory = directory
        if self.photo_archive:
            if (
                not self.photo_archive.startswith("gs://")
                and not Path(self.photo_archive).is_absolute()
            ):
                raise ValueError(
                    "Photo archive must be an absolute directory or gs:// prefix"
                )
        return self

    @property
    def archive_prefix(self) -> str | None:
        return (
            (self.photo_archive.rstrip("/\\") + "/" + self.run_id)
            if self.photo_archive
            else None
        )


def load_config(path: Path) -> RefreshConfig:
    return RefreshConfig.model_validate(
        yaml.safe_load(path.read_text(encoding="utf-8"))
    )
