"""Read-only supporting snapshots and transactional isolated schema creation."""

from __future__ import annotations

import os
import re
from uuid import UUID

import psycopg2
from psycopg2 import sql
from psycopg2.extras import Json, execute_values
from shapely.geometry import shape

from .artifacts import now, read_json, seal, verify, write_json
from .config import RefreshConfig
from .sources import ROOT, boundary, initialize

ORDER = [
    "data_sources",
    "asset_jobs",
    "blockface_jobs",
    "asset_locations",
    "curb_blockfaces",
    "nonsign_features",
    "meter_policies",
]


def connect(
    config: RefreshConfig, *, readonly: bool = True
) -> psycopg2.extensions.connection:
    connection = psycopg2.connect(
        dbname=config.database,
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        host=os.getenv("DB_HOST", "localhost"),
        port=os.getenv("DB_PORT", "5432"),
        connect_timeout=8,
    )
    connection.set_session(readonly=readonly, isolation_level="REPEATABLE READ")
    return connection


def columns(cur, schema: str, table: str) -> dict:
    cur.execute(
        "SELECT column_name, udt_name FROM information_schema.columns "
        "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
        (schema, table),
    )
    return dict(cur.fetchall())


def export_rows(
    cur, schema: str, table: str, condition, parameters: tuple
) -> list[dict]:
    types = columns(cur, schema, table)
    projection = sql.SQL("to_jsonb(t)")
    for name, kind in types.items():
        if kind in {"geometry", "geography"}:
            projection += sql.SQL(
                " || jsonb_build_object({}, ST_AsGeoJSON({}::geometry)::jsonb)"
            ).format(sql.Literal(name), sql.Identifier(name))
    cur.execute(
        sql.SQL("SELECT {} FROM {}.{} t WHERE {}").format(
            projection, sql.Identifier(schema), sql.Identifier(table), condition
        ),
        parameters,
    )
    return [row[0] for row in cur.fetchall()]


def audit_support(config: RefreshConfig) -> dict:
    initialize(config)
    result = {
        "audited_at": now(),
        "source_schema": config.support.schema_name,
        "jobs": {},
    }
    with connect(config) as conn, conn.cursor() as cur:
        for job_table, data_table in (
            ("blockface_jobs", "curb_blockfaces"),
            ("asset_jobs", "asset_locations"),
        ):
            cur.execute(
                sql.SQL(
                    "SELECT j.job_id::text,j.job_name,j.job_description,"
                    "j.job_timestamp,"
                    "count(d.*) FROM {}.{} j LEFT JOIN {}.{} d ON d.job_id=j.job_id "
                    "GROUP BY j.job_id ORDER BY j.job_timestamp"
                ).format(
                    sql.Identifier(config.support.schema_name),
                    sql.Identifier(job_table),
                    sql.Identifier(config.support.schema_name),
                    sql.Identifier(data_table),
                )
            )
            result["jobs"][job_table] = [list(row) for row in cur.fetchall()]
    write_json(config.run_directory / "support_audit.json", result, immutable=False)
    return result


def freeze_support(config: RefreshConfig) -> dict:
    initialize(config)
    config.support.require_pins()
    folder = config.run_directory / "support"
    if (folder / "manifest.json").exists():
        manifest = verify(folder)
        if manifest["pins"] != config.support.model_dump(mode="json"):
            raise ValueError("Supporting pins differ from the frozen snapshot")
        return manifest
    polygon, schema = boundary(config), config.support.schema_name
    jobs = [
        str(getattr(config.support, key))
        for key in ("fire_hydrant", "bus_stop", "parking_meters")
    ]
    with connect(config) as conn, conn.cursor() as cur:
        frames = {}
        frames["blockface_jobs"] = export_rows(
            cur,
            schema,
            "blockface_jobs",
            sql.SQL("job_id=%s"),
            (str(config.support.blockface_creator),),
        )
        frames["curb_blockfaces"] = export_rows(
            cur,
            schema,
            "curb_blockfaces",
            sql.SQL("job_id=%s AND ST_Intersects(geography,ST_GeomFromText(%s,4326))"),
            (str(config.support.blockface_creator), polygon.wkt),
        )
        frames["asset_jobs"] = export_rows(
            cur, schema, "asset_jobs", sql.SQL("job_id::text=ANY(%s)"), (jobs,)
        )
        frames["asset_locations"] = export_rows(
            cur, schema, "asset_locations", sql.SQL("job_id::text=ANY(%s)"), (jobs,)
        )
        location_ids = [row["asset_location_id"] for row in frames["asset_locations"]]
        frames["nonsign_features"] = export_rows(
            cur,
            schema,
            "nonsign_features",
            sql.SQL("feature_location::text=ANY(%s)"),
            (location_ids,),
        )
        frames["meter_policies"] = export_rows(
            cur,
            schema,
            "meter_policies",
            sql.SQL("job_id::text=ANY(%s)"),
            ([str(config.support.parking_meters)],),
        )
        source_ids = sorted(
            {row["data_source_id"] for row in frames["asset_locations"]}
        )
        frames["data_sources"] = export_rows(
            cur,
            schema,
            "data_sources",
            sql.SQL("data_source_id::text=ANY(%s)"),
            (source_ids,),
        )
        if (
            len(frames["blockface_jobs"]) != 1
            or not frames["curb_blockfaces"]
            or len(frames["asset_jobs"]) != len(set(jobs))
        ):
            raise ValueError("Pinned supporting jobs are missing or empty")
        locations = {row["asset_location_id"]: row for row in frames["asset_locations"]}
        for kind in ("fire_hydrant", "bus_stop"):
            features = [
                row
                for row in frames["nonsign_features"]
                if row["feature_type"] == kind
                and locations[row["feature_location"]]["job_id"]
                == str(getattr(config.support, kind))
            ]
            if not features:
                raise ValueError(
                    f"Pinned {kind} job does not contain matching features"
                )
        if not frames["meter_policies"] or any(
            row[key] not in locations
            for row in frames["meter_policies"]
            for key in ("start_asset_location_id", "end_asset_location_id")
        ):
            raise ValueError("Meter job or its endpoint dependencies are incomplete")
        for table, rows in frames.items():
            write_json(folder / f"{table}.json", rows)
    return seal(
        folder,
        {
            "captured_at": now(),
            "pins": config.support.model_dump(mode="json"),
            "counts": {table: len(rows) for table, rows in frames.items()},
        },
    )


def require_new_schema(cur, name: str) -> None:
    if not re.fullmatch(r"boston_(processing|review_cds)(?:_[a-z0-9_]{1,38})?", name):
        raise ValueError("Only isolated Boston run schemas can be created")
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (name,))
    cur.execute("SELECT 1 FROM pg_namespace WHERE nspname=%s", (name,))
    if cur.fetchone():
        raise ValueError(f"Schema already exists; refusing to overwrite {name}")
    cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))


def create_processing(cur, name: str) -> None:
    require_new_schema(cur, name)
    # Use only CREATE statements from the checked-in processing contract. Never
    # execute its historical DROP SCHEMA/extension/ownership setup.
    template = (ROOT / "sql_schema/00_create_staging.sql").read_text(encoding="utf-8")
    statements = template[template.index("CREATE TABLE staging_next.asset_jobs") :]
    if re.search(
        r"\b(DROP|TRUNCATE|DELETE|INSERT|UPDATE)\s+(TABLE|SCHEMA|FROM|INTO)\b",
        statements,
        re.I,
    ):
        raise ValueError("Unexpected mutation in processing schema template")
    cur.execute(statements.replace("staging_next.", f'"{name}".'))
    migration = (
        ROOT / "sql_schema/migrations/20261021_boston_review_evidence.sql"
    ).read_text(encoding="utf-8")
    cur.execute(migration.replace("__SCHEMA__", f'"{name}"'))


def insert_rows(cur, schema: str, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    types = columns(cur, schema, table)
    names = list(rows[0])
    if set(names) - set(types) or any(set(row) != set(names) for row in rows):
        raise ValueError(f"Unexpected columns in {table}")
    converted = []
    for row in rows:
        values = []
        for name in names:
            value = row[name]
            if types[name] in {"geometry", "geography"} and isinstance(value, dict):
                value = "SRID=4326;" + shape(value).wkt
            elif types[name] == "_uuid" and value is not None:
                # execute_values adapts a list of strings as text[], which
                # PostgreSQL cannot assign to uuid[]. An untyped array literal
                # is coerced by the destination column; validate every UUID.
                value = "{" + ",".join(str(UUID(str(item))) for item in value) + "}"
            elif types[name] in {"json", "jsonb"} and value is not None:
                value = Json(value)
            values.append(value)
        converted.append(tuple(values))
    query = sql.SQL("INSERT INTO {}.{} ({}) VALUES %s").format(
        sql.Identifier(schema),
        sql.Identifier(table),
        sql.SQL(",").join(map(sql.Identifier, names)),
    )
    execute_values(cur, query.as_string(cur), converted, page_size=500)


def load_processing(config: RefreshConfig, fresh_tables: dict) -> None:
    verify(config.run_directory / "support")
    with connect(config, readonly=False) as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout='10s'")
        create_processing(cur, config.processing_schema)
        for table in ORDER:
            rows = read_json(config.run_directory / "support" / f"{table}.json")
            insert_rows(cur, config.processing_schema, table, rows)
        for table in (
            "data_sources",
            "asset_jobs",
            "asset_locations",
            "signs",
            "images",
            "nonsign_features",
        ):
            insert_rows(
                cur, config.processing_schema, table, fresh_tables.get(table, [])
            )
