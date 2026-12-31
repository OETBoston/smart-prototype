"""Review exports and atomic materialization with standard CDS views."""

from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter

from curb_utils.policy_composition import policy_fingerprint
from psycopg2 import sql
from shapely.geometry import shape

from .artifacts import digest, read_json, seal, verify, write_json
from .config import RefreshConfig
from .database import ORDER, connect, create_processing, insert_rows, require_new_schema
from .runner import identifier

API_TABLES = (
    "curb_policy_colors",
    "curb_policies",
    "curb_zones",
    "curb_zone_policies",
    "curb_policy_rules",
    "curb_policy_time_spans",
    "curb_policy_rates",
)

# Each review row has at most one hyperlink. Stay below Excel's 65,530
# hyperlinks and 1,048,576 rows per worksheet, including the header.
REVIEW_SHEET_ROWS = 60_000


def append_review_sheet(
    workbook, title: str, columns: list[str], rows: list[dict]
) -> list[dict]:
    """Stream numbered parts within Excel's row and hyperlink limits."""
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    if not 1 <= REVIEW_SHEET_ROWS <= 65_530:
        raise ValueError("Review sheet size exceeds Excel's hyperlink limit")
    parts = []
    for start in range(0, max(1, len(rows)), REVIEW_SHEET_ROWS):
        number = len(parts) + 1
        name = title if len(rows) <= REVIEW_SHEET_ROWS else f"{title} {number}"
        sheet = workbook.create_sheet(name)
        part_rows = rows[start : start + REVIEW_SHEET_ROWS]
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = (
            f"A1:{get_column_letter(len(columns))}{len(part_rows) + 1}"
        )
        for index in range(1, len(columns) + 1):
            sheet.column_dimensions[get_column_letter(index)].width = 32
        header = [WriteOnlyCell(sheet, name) for name in columns]
        for cell in header:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="17365D")
        sheet.append(header)
        links = 0
        for row in part_rows:
            cells = []
            for name in columns:
                value = row[name]
                if isinstance(value, str) and len(value) > 32767:
                    value = value[:32700] + " [continued in the matching CSV]"
                cell = WriteOnlyCell(sheet, value)
                if isinstance(value, str):
                    cell.data_type = "s"  # Source text must never become a formula.
                if name == "street_view" and value:
                    cell.hyperlink = value
                    cell.style = "Hyperlink"
                    links += 1
                cells.append(cell)
            sheet.append(cells)
        parts.append(
            {"sheet": sheet.title, "data_rows": len(part_rows), "links": links}
        )
    return parts


def validate_review_workbook(path, parts: list[dict]) -> None:
    """Check every saved row and link with constant memory, without cell objects."""
    import posixpath
    from xml.etree import ElementTree as ET
    from zipfile import ZipFile

    namespace = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    relationship = (
        "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    )

    class Counts:
        def __init__(self) -> None:
            self.rows = 0
            self.links = 0

        def start(self, tag, attributes) -> None:
            if tag == namespace + "row":
                self.rows += 1
                if int(attributes["r"]) != self.rows or self.rows > 1_048_576:
                    raise ValueError("Invalid or oversized Excel row sequence")
            elif tag == namespace + "hyperlink":
                self.links += 1
                if self.links > 65_530:
                    raise ValueError("Excel worksheet exceeds the hyperlink limit")
            elif tag == namespace + "f":
                raise ValueError("Source evidence became an Excel formula")

        def end(self, tag) -> None:
            pass

        def data(self, data) -> None:
            pass

        def close(self) -> Counts:
            return self

    with ZipFile(path) as archive:
        sheets = ET.fromstring(archive.read("xl/workbook.xml")).find(
            namespace + "sheets"
        )
        targets = {
            row.attrib["Id"]: row.attrib["Target"]
            for row in ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        }
        if [s.attrib["name"] for s in sheets] != [p["sheet"] for p in parts]:
            raise ValueError("Review workbook worksheets do not reconcile")
        for sheet, part in zip(sheets, parts, strict=True):
            target = targets[sheet.attrib[relationship]]
            member = posixpath.normpath(posixpath.join("xl", target)).lstrip("/")
            parser = ET.XMLParser(target=Counts())
            with archive.open(member) as handle:
                while chunk := handle.read(1024 * 1024):
                    parser.feed(chunk)
            counts = parser.close()
            if counts.rows != part["data_rows"] + 1 or counts.links != part["links"]:
                raise ValueError("Review workbook lost records or Street View links")


def export_review(config: RefreshConfig) -> dict:
    if (config.run_directory / "review/manifest.json").exists():
        return verify(config.run_directory / "review")
    directory = config.run_directory / "prepared"
    prepared = verify(directory)
    candidates = read_json(directory / "candidates.json")
    observations = {
        o["observation_id"]: o for o in read_json(directory / "observations.json")
    }
    readings = read_json(directory / "readings.json")
    photos = {}
    for row in readings:
        photos.setdefault(row["observation_id"], []).append(
            row.get("uri")
            or row.get("archive_uri")
            or str(config.run_directory / row["folder"] / row["path"])
        )
    records = []
    for candidate in candidates:
        primary = observations[candidate["observation_ids"][0]]
        lat, lon = primary["latitude"], primary["longitude"]
        records.append(
            {
                "candidate_id": candidate["candidate_id"],
                "status": candidate["status"],
                "source_observations": "; ".join(candidate["observation_ids"]),
                "sign_type": candidate["fields"].get("sign_type", {}).get("value"),
                "activity": candidate["fields"].get("activity", {}).get("value"),
                "arrow": candidate["arrow"],
                "readable_fields": json.dumps(candidate["fields"], sort_keys=True),
                "issues": "; ".join(candidate["exceptions"]),
                "conflicting_fields": json.dumps(
                    [a for a in candidate["field_audit"] if a["action"] == "unresolved"]
                ),
                "longitude": lon,
                "latitude": lat,
                "photos": "; ".join(
                    sorted(
                        {
                            p
                            for oid in candidate["observation_ids"]
                            for p in photos.get(oid, [])
                        }
                    )
                ),
                "street_view": f"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={lat},{lon}",
                "review_decision": "",
                "review_notes": "",
            }
        )
    folder = config.run_directory / "review"
    folder.mkdir(exist_ok=True)
    records = [
        {
            key: json.dumps(value) if isinstance(value, (list, dict)) else value
            for key, value in row.items()
        }
        for row in records
    ]
    names = (
        list(records[0])
        if records
        else ["candidate_id", "status", "issues", "street_view"]
    )
    with (folder / "sign_review.csv").open(
        "w", newline="", encoding="utf-8-sig"
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=names)
        writer.writeheader()
        writer.writerows(records)
    from openpyxl import Workbook

    workbook = Workbook(write_only=True)
    workbook_parts = append_review_sheet(workbook, "Sign review", names, records)
    segments = read_json(directory / "segments.json")
    indexed = {row["segment_id"]: row for row in segments}
    candidate_index = {row["candidate_id"]: row for row in candidates}
    conflict_rows = []
    for entry in read_json(directory / "composition_audit.json"):
        center = shape(indexed[entry["segment_id"]]["geography"]).interpolate(
            0.5, normalized=True
        )
        for decision in entry["policy_decisions"]:
            if decision["action"] == "retained":
                continue
            conflict_rows.append(
                {
                    "segment_id": entry["segment_id"],
                    "action": decision["action"],
                    "reason": decision.get("reason"),
                    "left_candidate": decision["left"],
                    "right_candidate": decision["right"],
                    "left_policy": json.dumps(
                        candidate_index[decision["left"]]["policy"], sort_keys=True
                    ),
                    "right_policy": json.dumps(
                        candidate_index[decision["right"]]["policy"], sort_keys=True
                    ),
                    "winner": decision.get("winner"),
                    "longitude": center.x,
                    "latitude": center.y,
                    "street_view": f"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={center.y},{center.x}",
                    "review_decision": "",
                    "review_notes": "",
                }
            )
    covered = {oid for row in candidates for oid in row["observation_ids"]}
    source_rows = []
    by_observation = {}
    for row in readings:
        by_observation.setdefault(row["observation_id"], []).append(row)
    for oid, observation in observations.items():
        if oid in covered:
            continue
        evidence = by_observation.get(oid, [])
        status = (
            "survey_parent_location"
            if observation["source"] == "survey123"
            and observation.get("source_layer") == config.survey.parent_layer_id
            else "no_usable_image"
            if not evidence
            else "reading_error"
            if any(r.get("reading_error") for r in evidence)
            else "screened_nonregulatory"
            if all(
                r["screening"]["result"].get("relevant") == "no"
                or r["screening"]["result"].get("sign_present") == "no"
                for r in evidence
            )
            else "no_located_regulation"
        )
        lat, lon = observation["latitude"], observation["longitude"]
        source_rows.append(
            {
                "source_observation": oid,
                "status": status,
                "latitude": lat,
                "longitude": lon,
                "photos": "; ".join(photos.get(oid, [])),
                "screening": json.dumps([r["screening"]["result"] for r in evidence]),
                "street_view": f"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={lat},{lon}",
                "review_decision": "",
                "review_notes": "",
            }
        )
    for title, filename, extra in (
        ("Policy conflicts", "policy_conflicts", conflict_rows),
        ("Source exceptions", "source_exceptions", source_rows),
    ):
        columns = list(extra[0]) if extra else ["status", "review_notes"]
        with (folder / f"{filename}.csv").open(
            "w", newline="", encoding="utf-8-sig"
        ) as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            writer.writerows(extra)
        workbook_parts.extend(append_review_sheet(workbook, title, columns, extra))
    workbook.save(folder / "sign_review.xlsx")
    validate_review_workbook(folder / "sign_review.xlsx", workbook_parts)
    write_json(
        folder / "coverage.geojson",
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": row["geography"],
                    "properties": {k: v for k, v in row.items() if k != "geography"},
                }
                for row in segments
            ],
        },
    )
    summary = {
        "prepared_manifest_sha256": digest(directory / "manifest.json"),
        "counts": dict(Counter(row["review_status"] for row in segments)),
        "candidate_counts": dict(Counter(row["status"] for row in candidates)),
        "policy_conflict_rows": len(conflict_rows),
        "source_exception_rows": len(source_rows),
        "workbook_parts": workbook_parts,
        "segments": prepared["segments"],
        "api_verification": "pending database load",
        "frontend_verification": "pending",
    }
    return seal(folder, summary)


def publication_key(policy: dict) -> str:
    """Keep equal rules in separately named meter zones distinct."""
    name = policy.get("name") or None
    # Preserve existing deterministic identities for unnamed rules.
    key = policy_fingerprint(policy)
    if name is None:
        return key
    return hashlib.sha256(
        json.dumps([key, name], ensure_ascii=False).encode()
    ).hexdigest()


def api_rows(segments: list[dict], timestamp: str) -> dict:
    """One reviewed interval per zone preserves every cut and uncertainty boundary."""
    from api_updater.transformer import _create_policy_sub_elements

    rows = {name: [] for name in API_TABLES}
    seen = set()
    for segment in segments:
        zone = segment["segment_id"]
        rows["curb_zones"].append(
            {
                "curb_zone_id": zone,
                "geometry": segment["geography"],
                "published_date": timestamp,
                "last_updated_date": timestamp,
                "start_date": timestamp,
                "end_date": None,
            }
        )
        zone_policy_keys = set()
        for policy in segment["policy_list"]:
            key = publication_key(policy)
            # Independent sources can produce the same canonical rule on a zone.
            # Keep their evidence in processing; CDS stores one association per
            # zone/policy key, just as it stores one shared policy definition.
            if key in zone_policy_keys:
                continue
            zone_policy_keys.add(key)
            policy_id = identifier("api-policy:" + key)
            rows["curb_zone_policies"].append(
                {"curb_zone_id": zone, "curb_policy_id": policy_id}
            )
            if key in seen:
                continue
            seen.add(key)
            rules, spans, rates = _create_policy_sub_elements(policy_id, policy)
            # Mechanical descriptions preserve all qualifiers for review without
            # adding another generative inference or silently omitting schedules.
            description = json.dumps(
                {k: v for k, v in policy.items() if k != "priority"}, sort_keys=True
            )
            rows["curb_policies"].append(
                {
                    "curb_policy_id": policy_id,
                    "name": policy.get("name") or None,
                    "description": description,
                    "priority": policy["priority"],
                    "published_date": timestamp,
                    "policy_color_id": None,
                }
            )
            for table, values, id_name in (
                ("curb_policy_rules", rules, "rule_id"),
                ("curb_policy_time_spans", spans, "time_span_id"),
                ("curb_policy_rates", rates, "rate_id"),
            ):
                for index, value in enumerate(values):
                    value[id_name] = identifier(f"{policy_id}:{table}:{index}")
                    rows[table].append(value)
    return rows


def clone_api_contract(cur, target: str) -> None:
    # LIKE must not copy sequence defaults or a foreign dependency into a review schema.
    cur.execute(
        "SELECT table_name,column_name,column_default FROM information_schema.columns "
        "WHERE table_schema='public_cds' AND column_default LIKE '%nextval(%'"
    )
    if any(row[0] in API_TABLES for row in cur.fetchall()):
        raise ValueError(
            "CDS contract contains sequence defaults; explicit cloning required"
        )
    require_new_schema(cur, target)
    for table in API_TABLES:
        cur.execute(
            sql.SQL("CREATE TABLE {}.{} (LIKE public_cds.{} INCLUDING ALL)").format(
                sql.Identifier(target), sql.Identifier(table), sql.Identifier(table)
            )
        )
    cur.execute(
        "SELECT c.relname, con.conname, pg_get_constraintdef(con.oid) "
        "FROM pg_constraint con JOIN pg_class c ON c.oid=con.conrelid "
        "JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public_cds' AND con.contype='f'"
    )
    for table, name, definition in cur.fetchall():
        if table not in API_TABLES:
            continue
        if "REFERENCES public_cds." not in definition:
            raise ValueError("Unexpected external CDS foreign key")
        cur.execute(
            sql.SQL("ALTER TABLE {}.{} ADD CONSTRAINT {} {}").format(
                sql.Identifier(target),
                sql.Identifier(table),
                sql.Identifier(name),
                sql.SQL(definition.replace("public_cds.", f'"{target}".')),
            )
        )

    for view in ("vw_curb_policies", "vw_curb_zones"):
        cur.execute("SELECT pg_get_viewdef(%s::regclass,true)", (f"public_cds.{view}",))
        definition = cur.fetchone()[0]
        cur.execute(
            sql.SQL("CREATE VIEW {}.{} AS {}").format(
                sql.Identifier(target),
                sql.Identifier(view),
                sql.SQL(definition.replace("public_cds.", f'"{target}".')),
            )
        )


def api_fingerprint(cur) -> str:
    cur.execute(
        "SELECT table_name,column_name,data_type,udt_schema,udt_name,"
        "is_nullable,column_default "
        "FROM information_schema.columns WHERE table_schema='public_cds' "
        "ORDER BY table_name,ordinal_position"
    )
    contract = {"columns": cur.fetchall()}
    cur.execute(
        "SELECT c.relname,con.conname,pg_get_constraintdef(con.oid) "
        "FROM pg_constraint con JOIN pg_class c ON c.oid=con.conrelid "
        "JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public_cds' ORDER BY c.relname,con.conname"
    )
    contract["constraints"] = cur.fetchall()
    cur.execute(
        "SELECT viewname,definition FROM pg_views "
        "WHERE schemaname='public_cds' ORDER BY viewname"
    )
    contract["views"] = cur.fetchall()
    return hashlib.sha256(
        json.dumps(contract, default=str, sort_keys=True).encode()
    ).hexdigest()


def verify_api_policies(cur, target: str, expected: dict) -> None:
    for table in API_TABLES:
        if table == "curb_zones":
            continue
        projection = sql.SQL("to_jsonb(t)")
        if table == "curb_policy_time_spans":
            # The existing CDS contract stores this list as PostgreSQL array
            # text in varchar. Compare its elements without changing storage or
            # the API view. Invalid array text still fails closed at the cast.
            projection += sql.SQL(
                " || jsonb_build_object('designated_period', "
                "t.designated_period::text[])"
            )
        cur.execute(
            sql.SQL("SELECT {} FROM {}.{} t").format(
                projection, sql.Identifier(target), sql.Identifier(table)
            )
        )
        actual = [row[0] for row in cur.fetchall()]
        if len(actual) != len(expected[table]):
            raise ValueError(f"API row count differs for {table}")
        if not actual:
            continue
        keys = set(expected[table][0]) - {"published_date"}

        def canonical(row: dict, keys=keys) -> str:
            return json.dumps(
                {key: row[key] for key in keys}, sort_keys=True, default=str
            )

        if sorted(map(canonical, actual)) != sorted(map(canonical, expected[table])):
            raise ValueError(f"API content differs for {table}")


def check_database(config: RefreshConfig) -> dict:
    """Exercise DDL, copied support and CDS serialization, then roll everything back."""
    verify(config.run_directory / "support")
    conn = connect(config, readonly=False)
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout='10s'")
            cur.execute("SET LOCAL search_path=public,pg_catalog")
            fingerprint = api_fingerprint(cur)
            processing = config.processing_schema + "_check"
            target = config.review_schema + "_check"
            create_processing(cur, processing)
            for table in ORDER:
                insert_rows(
                    cur,
                    processing,
                    table,
                    read_json(config.run_directory / "support" / f"{table}.json"),
                )
            clone_api_contract(cur, target)
            face = read_json(config.run_directory / "support/curb_blockfaces.json")[0]
            from curb_utils.curb_cuts import CURB_CUT_POLICY

            from .artifacts import now

            sample = [
                {
                    "segment_id": identifier("contract-check"),
                    "geography": face["geography"],
                    "policy_list": [
                        CURB_CUT_POLICY,
                        {
                            "priority": 4,
                            "rules": [
                                {
                                    "activity": "parking",
                                    "max_stay": 30,
                                    "max_stay_unit": "minute",
                                    "user_classes": ["commercial_vehicle"],
                                }
                            ],
                            "time_spans": [
                                {
                                    "days_of_week": ["mon"],
                                    "months": [4, 5],
                                    "weeks_of_month": [1, 3],
                                    "time_of_day_start": "09:00",
                                    "time_of_day_end": "17:00",
                                    "designated_period": ["school days", "holidays"],
                                    "designated_period_except": True,
                                }
                            ],
                        },
                    ],
                }
            ]
            prepared_policy_count = 0
            if (config.run_directory / "prepared/manifest.json").exists():
                verify(config.run_directory / "prepared")
                policies = {
                    policy_fingerprint(policy): policy
                    for row in read_json(
                        config.run_directory / "prepared/segments.json"
                    )
                    for policy in row["policy_list"]
                }
                prepared_policy_count = len(policies)
                sample[0]["policy_list"].extend(policies.values())
            api = api_rows(sample, now())
            for table in API_TABLES:
                insert_rows(cur, target, table, api[table])
            verify_api_policies(cur, target, api)
            for view in ("vw_curb_policies", "vw_curb_zones"):
                cur.execute(
                    sql.SQL("SELECT count(*) FROM {}.{}").format(
                        sql.Identifier(target), sql.Identifier(view)
                    )
                )
                if not cur.fetchone()[0]:
                    raise ValueError("Empty API contract test view")
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT nspname FROM pg_namespace WHERE nspname=ANY(%s)",
                ([processing, target],),
            )
            if cur.fetchall():
                raise ValueError("Contract check rollback did not remove test schemas")
        result = {
            "api_contract_sha256": fingerprint,
            "database_contract_verified": True,
            "support_insert_verified": True,
            "rollback_verified": True,
            "prepared_unique_policies_checked": prepared_policy_count,
            "policy_time_spans_checked": len(api["curb_policy_time_spans"]),
            "http_api_verified": False,
            "frontend_verified": False,
        }
        write_json(
            config.run_directory / "database_preflight.json", result, immutable=False
        )
        return result
    finally:
        conn.rollback()
        conn.close()


def load_review(config: RefreshConfig, *, dry_run: bool = False) -> dict:
    from .quality_gate import require_quality

    require_quality(config)
    folder = config.run_directory / "prepared"
    prepared = verify(folder)
    review = verify(config.run_directory / "review")
    if review["prepared_manifest_sha256"] != digest(folder / "manifest.json"):
        raise ValueError("Prepared artifact differs from review export")
    if prepared["config"] != config.model_dump(mode="json"):
        raise ValueError("Run configuration changed after preparation")
    for source, expected in prepared["source_manifests"].items():
        verify(config.run_directory / source)
        if digest(config.run_directory / source / "manifest.json") != expected:
            raise ValueError("Frozen source manifest changed")
    if digest(config.run_directory / "boundary.geojson") != prepared["boundary_sha256"]:
        raise ValueError("Boundary changed")
    segments = read_json(folder / "segments.json")
    candidates = read_json(folder / "candidates.json")
    observations = read_json(folder / "observations.json")
    readings = read_json(folder / "readings.json")
    fresh = read_json(folder / "fresh_tables.json")
    stamp = read_json(config.run_directory / "run_manifest.json")["created_at"]
    api = api_rows(segments, stamp)
    geometry_job, policy_job = (
        identifier(config.run_id + ":segments"),
        identifier(config.run_id + ":policies"),
    )
    with connect(config, readonly=False) as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout='10s'")
        cur.execute("SET LOCAL search_path=public,pg_catalog")
        preflight = read_json(config.run_directory / "database_preflight.json")
        if api_fingerprint(cur) != preflight["api_contract_sha256"]:
            raise ValueError("CDS contract changed after the database preflight")
        create_processing(cur, config.processing_schema)
        for table in ORDER:
            insert_rows(
                cur,
                config.processing_schema,
                table,
                read_json(config.run_directory / "support" / f"{table}.json"),
            )
        for table in (
            "data_sources",
            "asset_jobs",
            "asset_locations",
            "signs",
            "images",
            "nonsign_features",
        ):
            insert_rows(cur, config.processing_schema, table, fresh.get(table, []))
        insert_rows(
            cur,
            config.processing_schema,
            "source_observations",
            [
                {
                    "observation_id": row["observation_id"],
                    "source": row["source"],
                    "original_point": {
                        "type": "Point",
                        "coordinates": [row["longitude"], row["latitude"]],
                    },
                    "evidence": row,
                }
                for row in observations
            ],
        )
        insert_rows(
            cur,
            config.processing_schema,
            "sign_readings",
            [
                {
                    "reading_id": row["reading_id"],
                    "observation_id": row["observation_id"],
                    "image_sha256": row["sha256"],
                    "result": row,
                }
                for row in readings
            ],
        )
        insert_rows(
            cur,
            config.processing_schema,
            "review_candidates",
            [
                {
                    "candidate_id": row["candidate_id"],
                    "status": row["status"],
                    "evidence": row,
                }
                for row in candidates
            ],
        )
        for table, job in (
            ("sign_reader_jobs", identifier(config.run_id + ":reader")),
            ("curb_segment_jobs", geometry_job),
            ("policy_handling_jobs", policy_job),
        ):
            insert_rows(
                cur,
                config.processing_schema,
                table,
                [
                    {
                        "job_id": job,
                        "job_timestamp": stamp,
                        "job_name": f"Boston {config.run_id} reviewed composition",
                        "job_description": digest(folder / "manifest.json"),
                    }
                ],
            )
        insert_rows(
            cur,
            config.processing_schema,
            "sign_policies",
            [
                {**row, "job_id": identifier(config.run_id + ":reader")}
                for row in read_json(folder / "sign_policies.json")
            ],
        )
        exceptions = []
        for category in ("evidence_audit", "location_audit", "cut_audit"):
            payload = read_json(folder / f"{category}.json")
            records = payload if isinstance(payload, list) else [payload]
            exceptions.extend(
                {
                    "exception_id": identifier(f"{category}:{i}"),
                    "category": category,
                    "details": row,
                }
                for i, row in enumerate(records)
            )
        insert_rows(cur, config.processing_schema, "review_exceptions", exceptions)
        sequences = Counter()
        segment_rows = []
        for row in segments:
            face = row["blockface_id"]
            segment_rows.append(
                {
                    "segment_id": row["segment_id"],
                    "blockface_id": face,
                    "job_id": geometry_job,
                    "segment_seq": sequences[face],
                    "is_left_side_oneway": row["is_left_side_oneway"],
                    "geography": row["geography"],
                }
            )
            sequences[face] += 1
        insert_rows(cur, config.processing_schema, "curb_segments", segment_rows)
        insert_rows(
            cur,
            config.processing_schema,
            "curb_segment_policies",
            [
                {
                    "segment_id": row["segment_id"],
                    "job_id": policy_job,
                    "policy_list": row["policy_list"],
                }
                for row in segments
            ],
        )
        insert_rows(
            cur,
            config.processing_schema,
            "curb_segment_features",
            [
                {"segment_id": row["segment_id"], "feature_id": feature}
                for row in segments
                for feature in row["curb_cut_feature_ids"]
            ],
        )
        audit = {
            row["segment_id"]: row
            for row in read_json(folder / "composition_audit.json")
        }
        insert_rows(
            cur,
            config.processing_schema,
            "review_coverage",
            [
                {
                    "segment_id": row["segment_id"],
                    "status": row["review_status"],
                    "audit": audit[row["segment_id"]],
                }
                for row in segments
            ],
        )
        clone_api_contract(cur, config.review_schema)
        for table in API_TABLES:
            insert_rows(cur, config.review_schema, table, api[table])
        verify_api_policies(cur, config.review_schema, api)
        cur.execute(
            sql.SQL(
                "CREATE VIEW {}.review_coverage AS SELECT * FROM {}.review_coverage"
            ).format(
                sql.Identifier(config.review_schema),
                sql.Identifier(config.processing_schema),
            )
        )
        cur.execute(
            sql.SQL(
                "SELECT curb_zone_id::text,ST_AsGeoJSON(geometry)::jsonb "
                "FROM {}.curb_zones"
            ).format(sql.Identifier(config.review_schema))
        )
        actual = {row[0]: shape(row[1]) for row in cur.fetchall()}
        if set(actual) != {row["segment_id"] for row in segments} or any(
            not actual[row["segment_id"]].equals_exact(shape(row["geography"]), 1e-8)
            for row in segments
        ):
            raise ValueError("Loaded API geometry differs from the reviewed artifact")
        for view in ("vw_curb_policies", "vw_curb_zones"):
            cur.execute(
                sql.SQL("SELECT count(*) FROM {}.{}").format(
                    sql.Identifier(config.review_schema), sql.Identifier(view)
                )
            )
            cur.fetchone()
        if dry_run:
            conn.rollback()
    report = {
        "status": "rolled_back" if dry_run else "committed",
        "processing_schema": config.processing_schema,
        "review_schema": config.review_schema,
        "zones": len(segments),
        "prepared_manifest_sha256": digest(folder / "manifest.json"),
        "database_views_verified": True,
        "http_api_verified": False,
        "frontend_verified": False,
    }
    write_json(
        config.run_directory / ("load_dry_run.json" if dry_run else "load_report.json"),
        report,
    )
    return report
