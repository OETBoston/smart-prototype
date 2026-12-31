"""Normalize surveyed curb cuts and overlay spans on existing curb segments.

Survey123 supplies widths in feet and midpoint coordinates. These
helpers neither interpret sign repeats nor perform network/database writes.
Apply the overlay after tiny-segment handling and before boundary clipping.
"""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from math import isfinite
from uuid import NAMESPACE_URL, UUID, uuid5

import geopandas as gpd
import pandas as pd
from shapely.geometry import LineString, Point
from shapely.ops import substring

CURB_CUT_POLICY = {"rules": [{"activity": "no parking"}], "priority": 3}
MEASUREMENT_CRS = "EPSG:2249"
_EPSILON_FT = 1e-6
_GEOMETRY_TOLERANCE_FT = 0.01


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _global_id(value: object) -> str | None:
    try:
        return str(UUID(str(value).strip().strip("{}")))
    except (ValueError, TypeError, AttributeError):
        return None


def _survey_point(parent: dict, attrs: dict) -> tuple[float, float] | None:
    """Read WGS84 query geometry; the ArcGIS query must request outSR=4326."""
    geometry = parent.get("geometry") or {}
    if geometry:
        spatial_ref = geometry.get("spatialReference") or {}
        wkid = spatial_ref.get("latestWkid", spatial_ref.get("wkid", 4326))
        if str(wkid) != "4326":
            return None
        longitude = _finite_number(geometry.get("x"))
        latitude = _finite_number(geometry.get("y"))
    else:
        longitude = _finite_number(attrs.get("longitude"))
        latitude = _finite_number(attrs.get("latitude"))
    if (
        longitude is None
        or latitude is None
        or not -180 <= longitude <= 180
        or not -90 <= latitude <= 90
    ):
        return None
    return longitude, latitude


def normalize_survey_cuts(
    parents: list[dict], source_url: str, layer_id: int = 0
) -> tuple[list[dict], list[dict]]:
    """Return unique valid cuts and exceptions from ArcGIS parent features.

    Accept ArcGIS {attributes, geometry} features or flat records containing
    longitude/latitude. A repeat record and photograph are not prerequisites
    for a physical cut. Exact duplicate observations retain a deterministic
    representative; conflicting observations of one parent GlobalID are all
    rejected for review. Raw attributes and geometry remain available.
    """
    source_url = source_url.strip().rstrip("/")
    if not source_url:
        raise ValueError("A source URL is required for stable cut identifiers.")
    if source_url.endswith(f"/FeatureServer/{layer_id}"):
        source_url = source_url.rsplit("/", 1)[0]
    candidates: list[dict] = []
    exceptions: list[dict] = []
    for source_index, parent in enumerate(parents):
        raw_attrs = parent.get("attributes", parent)
        attrs = {str(key).lower(): value for key, value in raw_attrs.items()}
        if str(attrs.get("curb_cut", "")).strip().lower() not in {"yes", "true", "1"}:
            continue
        parent_id = _global_id(attrs.get("globalid", attrs.get("global_id")))
        width = _finite_number(attrs.get("curb_cut_length"))
        point = _survey_point(parent, attrs)
        record = {
            "source_index": source_index,
            "source_location_id": parent_id,
            "source_url": source_url,
            "layer_id": layer_id,
            "source_attributes": deepcopy(raw_attrs),
            "source_geometry": deepcopy(parent.get("geometry")),
        }
        errors = []
        if parent_id is None:
            errors.append("invalid_globalid")
        if width is None or width <= 0:
            errors.append("invalid_width")
        if point is None:
            errors.append("invalid_point")
        if errors:
            exceptions.append({**record, "status": "rejected", "reason": errors})
            continue
        identity = f"{source_url}/{layer_id}/{parent_id}/curb_cut"
        record.update(
            feature_id=str(uuid5(NAMESPACE_URL, f"{identity}/feature")),
            asset_location_id=str(uuid5(NAMESPACE_URL, f"{identity}/location")),
            feature_type="curb_cut",
            width_ft=width,
            longitude=point[0],
            latitude=point[1],
        )
        candidates.append(record)

    by_parent: dict[str, list[dict]] = defaultdict(list)
    for record in candidates:
        by_parent[record["source_location_id"]].append(record)
    unique: list[dict] = []
    seen_observations: dict[tuple, str] = {}
    for parent_id, observations in sorted(by_parent.items()):
        signatures = {
            (row["longitude"], row["latitude"], row["width_ft"]) for row in observations
        }
        if len(signatures) != 1:
            exceptions.extend(
                {**row, "status": "rejected", "reason": ["conflicting_globalid"]}
                for row in observations
            )
            continue
        signature = next(iter(signatures))
        for index, record in enumerate(observations):
            duplicate_of = seen_observations.get(signature)
            if index or duplicate_of:
                reason = "duplicate_record" if index else "duplicate_observation"
                exceptions.append(
                    {
                        **record,
                        "status": "rejected",
                        "reason": [reason],
                        "duplicate_of": duplicate_of or parent_id,
                    }
                )
            else:
                unique.append(record)
                seen_observations[signature] = parent_id
    return unique, exceptions


def _require_geometry(frame: gpd.GeoDataFrame, name: str) -> None:
    if not isinstance(frame, gpd.GeoDataFrame) or frame.crs is None:
        raise ValueError(f"{name} must be a GeoDataFrame with an explicit CRS.")


def blockface_point_measures(
    point: Point, blockface: LineString
) -> tuple[float, list[float]]:
    """Return all nearest path positions, preserving repeated/self-crossing edges.

    Coordinates must use EPSG:2249. Adjacent edges meeting at one vertex share
    one measure; the same physical point at different chainages is ambiguous.
    """
    candidates = []
    offset = 0.0
    coordinates = list(blockface.coords)
    for start, end in zip(coordinates[:-1], coordinates[1:], strict=True):
        edge = LineString([start, end])
        if edge.length > 0:
            candidates.append((point.distance(edge), offset + edge.project(point)))
        offset += edge.length
    if not candidates:
        raise ValueError("Original blockface has no positive-length edges")
    minimum = min(distance for distance, _ in candidates)
    positions = []
    for measure in sorted(
        measure for distance, measure in candidates if distance <= minimum + _EPSILON_FT
    ):
        if not positions or measure - positions[-1] > _EPSILON_FT:
            positions.append(measure)
    return minimum, positions


def blockface_segment_measures(
    line: LineString, blockface: LineString
) -> tuple[float, float]:
    """Locate one unambiguous oriented segment interval without simplifying paths."""
    if (
        not isinstance(line, LineString)
        or line.is_empty
        or not line.is_valid
        or line.length <= _EPSILON_FT
    ):
        raise ValueError("Existing segments must be nonempty valid LineStrings")
    _, starts = blockface_point_measures(Point(line.coords[0]), blockface)
    _, ends = blockface_point_measures(Point(line.coords[-1]), blockface)
    matches = []
    for start in starts:
        for end in ends:
            if (
                abs(end - start) <= _EPSILON_FT
                or abs(line.length - abs(end - start)) > _GEOMETRY_TOLERANCE_FT
            ):
                continue
            expected = substring(blockface, start, end)
            if line.hausdorff_distance(expected) > _GEOMETRY_TOLERANCE_FT:
                continue
            # Hausdorff distance alone does not distinguish loop traversal order.
            if any(
                line.interpolate(fraction, normalized=True).distance(
                    expected.interpolate(fraction, normalized=True)
                )
                > _GEOMETRY_TOLERANCE_FT
                for fraction in (0.25, 0.5, 0.75)
            ):
                continue
            matches.append((start, end))
    if not matches:
        raise ValueError("An existing segment does not follow its original blockface.")
    if len(matches) != 1:
        raise ValueError(
            "An existing segment has ambiguous positions on its blockface."
        )
    return matches[0]


def _segment_extent(line: LineString, blockface: LineString) -> tuple[float, float]:
    start, end = blockface_segment_measures(line, blockface)
    return min(start, end), max(start, end)


def _coverage_length(start: float, end: float, extents: list[tuple]) -> float:
    """Count coverage once even if baseline segments happen to overlap."""
    covered = 0.0
    last_end = start
    for low, high in sorted(extents):
        low, high = max(low, start, last_end), min(high, end)
        if high > low:
            covered += high - low
            last_end = high
    return covered


def overlay_curb_cuts(
    segments: gpd.GeoDataFrame,
    blockfaces: gpd.GeoDataFrame,
    cuts: gpd.GeoDataFrame,
    max_distance_ft: float = 30,
) -> tuple[gpd.GeoDataFrame, pd.DataFrame, list[dict]]:
    """Split at cut boundaries and preserve all overlapping feature associations.

    Preserve the input geometry-column name and CRS. Add source_segment_id for
    policy inheritance and curb_cut_feature_ids for consolidation barriers.
    Memberships have feature_id and segment_id columns. With no accepted cuts,
    return an exact copy with the original segment schema and identifiers.

    Reject nearest-blockface ties within 1e-6 ft and incomplete baseline coverage
    rather than choosing a blockface or silently losing part of a restriction.
    """
    memberships = pd.DataFrame(columns=["feature_id", "segment_id"])
    audit: list[dict] = []
    if cuts.empty:
        return segments.copy(), memberships, audit
    for name, frame in (
        ("segments", segments),
        ("blockfaces", blockfaces),
        ("cuts", cuts),
    ):
        _require_geometry(frame, name)
    distance_limit = _finite_number(max_distance_ft)
    if distance_limit is None or distance_limit < 0:
        raise ValueError("max_distance_ft must be finite and nonnegative.")
    if segments["segment_id"].isna().any() or segments["segment_id"].duplicated().any():
        raise ValueError("Existing segment IDs must be non-null and unique.")
    if (
        blockfaces["blockface_id"].isna().any()
        or blockfaces["blockface_id"].duplicated().any()
    ):
        raise ValueError("Original blockface IDs must be non-null and unique.")

    projected_segments = segments.to_crs(MEASUREMENT_CRS)
    projected_faces = blockfaces.to_crs(MEASUREMENT_CRS)
    projected_cuts = cuts.to_crs(MEASUREMENT_CRS)
    faces = dict(
        zip(
            projected_faces["blockface_id"].map(str),
            projected_faces.geometry,
            strict=True,
        )
    )
    for line in faces.values():
        if (
            not isinstance(line, LineString)
            or line.is_empty
            or not line.is_valid
            or line.length <= _EPSILON_FT
        ):
            raise ValueError("Original blockfaces must be nonempty valid LineStrings.")
    geometry_col = segments.geometry.name
    segment_extents: dict[str, list[tuple]] = defaultdict(list)
    segment_measures: dict[str, tuple[float, float]] = {}
    for _, row in projected_segments.iterrows():
        face_id = str(row["blockface_id"])
        if face_id not in faces:
            raise ValueError(f"Missing original blockface {face_id}.")
        line = row[geometry_col]
        if not isinstance(line, LineString) or line.is_empty:
            raise ValueError("Existing segments must be nonempty LineStrings.")
        start, end = blockface_segment_measures(line, faces[face_id])
        segment_measures[str(row["segment_id"])] = (start, end)
        segment_extents[face_id].append((min(start, end), max(start, end)))

    intervals: dict[str, list[dict]] = defaultdict(list)
    duplicate_ids = set(
        projected_cuts.loc[
            projected_cuts["feature_id"].duplicated(keep=False), "feature_id"
        ].map(str)
    )
    for _, cut in projected_cuts.iterrows():
        feature_id = str(cut["feature_id"])
        width = _finite_number(cut["width_ft"])
        entry = {"feature_id": feature_id, "width_ft": width, "status": "rejected"}
        point = cut[projected_cuts.geometry.name]
        if pd.isna(cut["feature_id"]) or feature_id in duplicate_ids:
            entry["reason"] = "missing_or_duplicate_feature_id"
        elif width is None or width <= 0:
            entry["reason"] = "invalid_width"
        elif not isinstance(point, Point) or point.is_empty or not point.is_valid:
            entry["reason"] = "invalid_point"
        elif not faces:
            entry["reason"] = "no_blockfaces"
        else:
            distances = sorted(
                (point.distance(line), key) for key, line in faces.items()
            )
            nearest_distance, face_id = distances[0]
            entry["snap_distance_ft"] = nearest_distance
            if nearest_distance > distance_limit + _EPSILON_FT:
                entry["reason"] = "unsnapped"
            else:
                ties = [
                    key
                    for distance, key in distances
                    if abs(distance - nearest_distance) <= _EPSILON_FT
                ]
                if len(ties) > 1:
                    entry.update(reason="ambiguous_blockface", candidates=ties)
                else:
                    line = faces[face_id]
                    _, positions = blockface_point_measures(point, line)
                    if len(positions) != 1:
                        entry.update(
                            reason="ambiguous_blockface_position",
                            blockface_id=face_id,
                            candidate_measures_ft=positions,
                        )
                        audit.append(entry)
                        continue
                    midpoint = positions[0]
                    start = max(0.0, midpoint - width / 2)
                    end = min(line.length, midpoint + width / 2)
                    covered = _coverage_length(start, end, segment_extents[face_id])
                    entry.update(
                        blockface_id=face_id,
                        midpoint_ft=midpoint,
                        start_ft=start,
                        end_ft=end,
                        covered_width_ft=covered,
                    )
                    if covered < end - start - _EPSILON_FT:
                        entry["reason"] = "incomplete_segment_coverage"
                    elif end - start <= _EPSILON_FT:
                        entry["reason"] = "empty_span"
                    else:
                        clipped = end - start < width - _EPSILON_FT
                        entry.update(
                            status="clipped" if clipped else "accepted", clipped=clipped
                        )
                        intervals[face_id].append(entry)
        audit.append(entry)
    if not intervals:
        return segments.copy(), memberships, audit

    output: list[dict] = []
    members: list[dict] = []
    for _, row in projected_segments.iterrows():
        line = row[geometry_col]
        face_id = str(row["blockface_id"])
        measure_start, measure_end = segment_measures[str(row["segment_id"])]
        low, high = min(measure_start, measure_end), max(measure_start, measure_end)
        relevant = [
            cut
            for cut in intervals.get(face_id, [])
            if min(high, cut["end_ft"]) - max(low, cut["start_ft"]) > _EPSILON_FT
        ]
        positions = [0.0, line.length]
        for cut in relevant:
            for bound in (cut["start_ft"], cut["end_ft"]):
                if low + _EPSILON_FT < bound < high - _EPSILON_FT:
                    positions.append(
                        abs(bound - measure_start) * line.length / (high - low)
                    )
        positions.sort()
        unique_positions = [positions[0]]
        for position in positions[1:]:
            if position - unique_positions[-1] > _EPSILON_FT:
                unique_positions.append(position)
        bounds = zip(unique_positions[:-1], unique_positions[1:], strict=True)
        for piece_index, (start, end) in enumerate(bounds):
            piece = row.to_dict()
            piece["source_segment_id"] = row["segment_id"]
            piece[geometry_col] = substring(line, start, end)
            midpoint = measure_start + (measure_end - measure_start) * (
                (start + end) / (2 * line.length)
            )
            feature_ids = tuple(
                sorted(
                    cut["feature_id"]
                    for cut in relevant
                    if cut["start_ft"] < midpoint < cut["end_ft"]
                )
            )
            piece["curb_cut_feature_ids"] = feature_ids
            if len(unique_positions) > 2:
                identity = f"curb-cut-segment/{row['segment_id']}/{start:.9f}/{end:.9f}"
                piece["segment_id"] = str(uuid5(NAMESPACE_URL, identity))
            for prefix, is_outer in (
                ("upstream", piece_index == 0),
                ("downstream", piece_index == len(unique_positions) - 2),
            ):
                if not is_outer:
                    for column in piece:
                        if column.startswith(f"{prefix}_"):
                            piece[column] = None
            if "seg_length" in piece:
                piece["seg_length"] = end - start
            piece["_original_seq"] = row["segment_seq"]
            piece["_piece_index"] = piece_index
            output.append(piece)
            members.extend(
                {"feature_id": feature_id, "segment_id": piece["segment_id"]}
                for feature_id in feature_ids
            )
    result = gpd.GeoDataFrame(output, geometry=geometry_col, crs=MEASUREMENT_CRS)
    for face_id in intervals:
        indices = (
            result.loc[result["blockface_id"].map(str) == face_id]
            .sort_values(["_original_seq", "_piece_index"], kind="stable")
            .index
        )
        result.loc[indices, "segment_seq"] = range(len(indices))
    result = result.drop(columns=["_original_seq", "_piece_index"]).to_crs(segments.crs)
    # Avoid projection round-trip drift on every unsplit original geometry.
    originals = dict(
        zip(segments["segment_id"].map(str), segments.geometry, strict=True)
    )
    for index, piece in result.iterrows():
        if str(piece["segment_id"]) in originals:
            result.at[index, geometry_col] = originals[str(piece["segment_id"])]
    memberships = pd.DataFrame(members, columns=["feature_id", "segment_id"])
    return result, memberships, audit
