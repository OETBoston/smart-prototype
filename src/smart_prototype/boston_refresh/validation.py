"""Spatial and source reconciliation gates independent of policy interpretation."""

from collections import defaultdict

import geopandas as gpd
from shapely.affinity import translate
from shapely.geometry import shape
from shapely.ops import unary_union
from shapely.prepared import prep

from .geometry import clip_path


class CoverageError(ValueError):
    """A failed spatial gate with complete, serializable diagnostics."""

    def __init__(self, message: str, diagnostics: dict) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics


def sign_locations(
    points: gpd.GeoDataFrame, faces: gpd.GeoDataFrame, tolerance: float
) -> tuple[gpd.GeoDataFrame, list[dict]]:
    if points.empty:
        return points, []
    joined = gpd.sjoin_nearest(
        points.to_crs(2249),
        faces[["blockface_id", faces.geometry.name]].to_crs(2249),
        how="left",
        max_distance=tolerance,
        distance_col="distance_ft",
    )
    accepted, audit = [], []
    for key, group in joined.groupby("ps_id", sort=True):
        matches = sorted(set(group["blockface_id"].dropna().map(str)))
        status = (
            "accepted" if len(matches) == 1 else "ambiguous" if matches else "unsnapped"
        )
        if status == "accepted":
            accepted.append(key)
        audit.append(
            {
                "asset_location_id": str(key),
                "status": status,
                "blockface_ids": matches,
                "distance_ft": float(group.distance_ft.min()) if matches else None,
            }
        )
    return points[points.ps_id.isin(accepted)].copy(), audit


def coverage(
    faces: gpd.GeoDataFrame, segments: list[dict], polygon, tolerance_ft: float = 0.05
) -> dict:
    """Fail on missing faces, overlapping intervals or unexplained geometry loss."""

    # The Boston polygon is large. Build its spatial index and tolerance buffer
    # once, rather than reconstructing that buffer for every final segment.
    prep(polygon)
    buffered_boundary = prep(polygon.buffer(1e-10))
    expected = {}
    for row in faces.to_crs(4326).itertuples():
        parts = clip_path(row.geography, polygon)
        if parts:
            expected[str(row.blockface_id)] = unary_union(parts)
    actual = defaultdict(list)
    ids = set()
    for segment in segments:
        key = segment["segment_id"]
        if key in ids:
            raise ValueError("Duplicate final segment identity")
        ids.add(key)
        geometry = shape(segment["geography"])
        if (
            geometry.is_empty
            or not geometry.is_valid
            or not buffered_boundary.covers(geometry)
        ):
            raise ValueError("Invalid or outside-Boston final coverage")
        actual[str(segment["blockface_id"])].append(geometry)
    if set(expected) != set(actual):
        missing = sorted(set(expected) - set(actual))
        unexpected = sorted(set(actual) - set(expected))
        raise CoverageError(
            "Final coverage does not account for every selected blockface: "
            f"{len(missing)} missing, {len(unexpected)} unexpected; "
            f"missing examples={missing[:5]}, unexpected examples={unexpected[:5]}",
            {"missing_blockfaces": missing, "unexpected_blockfaces": unexpected},
        )
    # Transform all geometries together: constructing a CRS transformer and a
    # GeoSeries for each of 24,000 blockfaces dominated the remaining checks.
    geometries, slices = [], {}
    for face, reference in expected.items():
        start = len(geometries)
        geometries.extend([reference, *actual[face]])
        slices[face] = (start, len(geometries))
    projected = gpd.GeoSeries(geometries, crs=4326).to_crs(2249).array
    errors, length = [], 0.0
    for face, (start, end) in slices.items():
        reference = projected[start]
        pieces = list(projected[start + 1 : end])
        union = unary_union(pieces)
        overlap = sum(p.length for p in pieces) - union.length
        # At State Plane coordinates (~3 million feet), buffering near-coincident
        # segment endpoints can lose whole strips to floating-point cancellation.
        # A shared local origin preserves distances and the existing tolerance.
        origin_x, origin_y = reference.bounds[:2]
        local_reference = translate(reference, -origin_x, -origin_y)
        local_union = translate(union, -origin_x, -origin_y)
        missing = local_reference.difference(local_union.buffer(tolerance_ft)).length
        extra = local_union.difference(local_reference.buffer(tolerance_ft)).length
        if overlap > 0.001 or missing > tolerance_ft or extra > tolerance_ft:
            errors.append(
                {
                    "blockface_id": face,
                    "overlap_ft": overlap,
                    "missing_ft": missing,
                    "extra_ft": extra,
                }
            )
        length += union.length
    if errors:
        raise CoverageError(
            f"Unexplained coverage changes: {errors[:10]}",
            {"geometry_errors": errors},
        )
    return {
        "blockfaces": len(expected),
        "segments": len(segments),
        "coverage_ft": length,
        "tolerance_ft": tolerance_ft,
        "gaps_and_overlaps_verified": True,
    }
