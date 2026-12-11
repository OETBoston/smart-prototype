"""SQL for the explorer. Schema names come from validated settings."""

from __future__ import annotations

from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID

from .db import get_engine
from .settings import Settings

MAX_ASSET_LOCATIONS = 20_000


def fetch_zones(settings: Settings) -> dict[str, Any]:
    """Active curb zones as a GeoJSON FeatureCollection."""
    sql = text(
        f"""
        SELECT jsonb_build_object(
            'type', 'Feature',
            'id', z.curb_zone_id,
            'geometry', z.geometry_json::jsonb,
            'properties', to_jsonb(z) - 'geometry' - 'geometry_json'
        ) AS feature
        FROM {settings.api_db_schema}.vw_curb_zones z
        WHERE z.geometry IS NOT NULL
          AND (z.end_date IS NULL OR z.end_date > now())
        """
    )
    with get_engine(settings, settings.api_db_name).connect() as conn:
        features = [row.feature for row in conn.execute(sql)]
    return {"type": "FeatureCollection", "features": features}


def fetch_policies(settings: Settings) -> dict[str, Any]:
    """All policies keyed by curb_policy_id (rules, time spans, rates, colors inline)."""
    sql = text(
        f"""
        SELECT p.curb_policy_id::text AS id, to_jsonb(p) AS policy
        FROM {settings.api_db_schema}.vw_curb_policies p
        """
    )
    with get_engine(settings, settings.api_db_name).connect() as conn:
        return {row.id: row.policy for row in conn.execute(sql)}


def fetch_sign_reader_jobs(settings: Settings) -> list[dict[str, Any]]:
    sql = text(
        f"""
        SELECT job_id::text AS job_id, job_name, job_description,
               job_timestamp::text AS job_timestamp
        FROM {settings.staging_db_schema}.sign_reader_jobs
        ORDER BY job_timestamp DESC
        """
    )
    with get_engine(settings, settings.staging_db_name).connect() as conn:
        return [dict(r._mapping) for r in conn.execute(sql)]


def fetch_assets(
    settings: Settings,
    bbox: tuple[float, float, float, float] | None,
    job_ids: list[str] | None,
) -> dict[str, Any]:
    """Asset locations (signs, non-sign features, meter zones) as GeoJSON points.

    For each sign we use the sign_policies of the requested job(s); when several
    jobs cover a sign, only its most recent job is used.
    """
    s = settings.staging_db_schema
    job_filter = "WHERE sp.job_id = ANY(:job_ids)" if job_ids else ""
    bbox_filter = (
        "AND al.location && ST_MakeEnvelope(:west, :south, :east, :north, 4326)"
        if bbox
        else ""
    )
    stmt = text(
        f"""
        WITH latest AS (
            SELECT DISTINCT ON (sp.sign_id) sp.sign_id, sp.job_id
            FROM {s}.sign_policies sp
            JOIN {s}.sign_reader_jobs j ON j.job_id = sp.job_id
            {job_filter}
            ORDER BY sp.sign_id, j.job_timestamp DESC
        ),
        sign_data AS (
            SELECT sg.sign_location_id,
                jsonb_build_object(
                    'sign_id', sg.sign_id,
                    'source_sign_id', sg.source_sign_id,
                    'sign_type_code', sg.sign_type_code,
                    'sign_notes', sg.sign_notes,
                    'added_date', sg.added_date,
                    'sign_removed_date', sg.sign_removed_date,
                    'images', COALESCE((
                        SELECT jsonb_agg(jsonb_build_object(
                            'image_id', i.image_id,
                            'image_date', i.image_date,
                            'uri_scheme', split_part(i.uri, ':', 1)
                        ) ORDER BY i.image_date)
                        FROM {s}.images i WHERE i.sign_id = sg.sign_id
                    ), '[]'::jsonb),
                    'policies', COALESCE((
                        SELECT jsonb_agg(jsonb_build_object(
                            'sign_policy_id', sp.sign_policy_id,
                            'job_id', sp.job_id,
                            'policy', sp.policy_json,
                            'arrow', sp.policy_arrow,
                            'ai_commentary', sp.ai_commentary,
                            'cds_override', sp.cds_override,
                            'cds_override_commentary', sp.cds_override_commentary
                        ))
                        FROM latest l
                        JOIN {s}.sign_policies sp
                          ON sp.sign_id = l.sign_id AND sp.job_id = l.job_id
                        WHERE l.sign_id = sg.sign_id
                    ), '[]'::jsonb)
                ) AS sign
            FROM {s}.signs sg
        )
        SELECT jsonb_build_object(
            'type', 'Feature',
            'id', al.asset_location_id,
            'geometry', ST_AsGeoJSON(al.location)::jsonb,
            'properties', jsonb_build_object(
                'asset_location_id', al.asset_location_id,
                'source_location_id', al.source_location_id,
                'signs', COALESCE(sd.signs, '[]'::jsonb),
                'features', COALESCE(nf.features, '[]'::jsonb),
                'meters', COALESCE(mp.meters, '[]'::jsonb)
            )
        ) AS feature
        FROM {s}.asset_locations al
        LEFT JOIN LATERAL (
            SELECT jsonb_agg(sign) AS signs FROM sign_data
            WHERE sign_data.sign_location_id = al.asset_location_id
        ) sd ON true
        LEFT JOIN LATERAL (
            SELECT jsonb_agg(jsonb_build_object(
                'feature_id', f.feature_id,
                'feature_type', f.feature_type,
                'feature_description', f.feature_description)) AS features
            FROM {s}.nonsign_features f
            WHERE f.feature_location = al.asset_location_id
        ) nf ON true
        LEFT JOIN LATERAL (
            SELECT jsonb_agg(jsonb_build_object(
                'meter_policy_id', m.meter_policy_id,
                'name', m.name,
                'policy', m.policy_json,
                'role', CASE WHEN m.start_asset_location_id = al.asset_location_id
                             THEN 'start' ELSE 'end' END)) AS meters
            FROM {s}.meter_policies m
            WHERE al.asset_location_id IN (m.start_asset_location_id, m.end_asset_location_id)
        ) mp ON true
        WHERE (sd.signs IS NOT NULL OR nf.features IS NOT NULL OR mp.meters IS NOT NULL)
        {bbox_filter}
        LIMIT {MAX_ASSET_LOCATIONS + 1}
        """
    )
    params: dict[str, Any] = {}
    if job_ids:
        params["job_ids"] = job_ids
        stmt = stmt.bindparams(bindparam("job_ids", type_=ARRAY(UUID(as_uuid=False))))
    if bbox:
        params.update(zip(("west", "south", "east", "north"), bbox))
    with get_engine(settings, settings.staging_db_name).connect() as conn:
        features = [row.feature for row in conn.execute(stmt, params)]
    truncated = len(features) > MAX_ASSET_LOCATIONS
    return {
        "type": "FeatureCollection",
        "features": features[:MAX_ASSET_LOCATIONS],
        "truncated": truncated,
    }


def fetch_image_uris(settings: Settings, image_ids: list[str]) -> dict[str, str]:
    stmt = text(
        f"SELECT image_id::text AS id, uri FROM {settings.staging_db_schema}.images "
        "WHERE image_id = ANY(:ids)"
    ).bindparams(bindparam("ids", type_=ARRAY(UUID(as_uuid=False))))
    with get_engine(settings, settings.staging_db_name).connect() as conn:
        return {r.id: r.uri for r in conn.execute(stmt, {"ids": image_ids})}
