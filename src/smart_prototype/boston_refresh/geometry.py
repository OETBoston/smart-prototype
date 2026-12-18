"""Clip blockfaces and segments to the boundary in their original travel order."""

from shapely.geometry import GeometryCollection, LineString, MultiLineString, Point
from shapely.geometry.base import BaseGeometry


def _lines(geometry: BaseGeometry) -> list[LineString]:
    if geometry.is_empty:
        return []
    if isinstance(geometry, LineString):
        return [geometry]
    if isinstance(geometry, (MultiLineString, GeometryCollection)):
        return [line for part in geometry.geoms for line in _lines(part)]
    return []


def clip_path(line: LineString, boundary: BaseGeometry) -> list[LineString]:
    """Clip in source coordinates without noding or dissolving repeated edges.

    Polygon intersection of a whole nonsimple line can alter its original path.
    Intersect individual straight edges and join only adjacent retained intervals.
    """
    if boundary.covers(line):
        return [line]
    paths: list[list[tuple]] = []
    last_end = None
    offset = 0.0
    coordinates = list(line.coords)
    for start, end in zip(coordinates, coordinates[1:], strict=False):
        edge = LineString([start, end])
        if edge.length == 0:
            continue
        intervals = []
        for part in _lines(edge.intersection(boundary)):
            low = edge.project(Point(part.coords[0]))
            high = edge.project(Point(part.coords[-1]))
            if low > high:
                low, high = high, low
                part = LineString(list(part.coords)[::-1])
            if high > low:
                intervals.append((low, high, part))
        for low, high, part in sorted(intervals, key=lambda item: item[0]):
            # This tolerance is angular source-coordinate precision, not a buffer.
            contiguous = last_end is not None and abs(offset + low - last_end) <= 1e-12
            if contiguous:
                paths[-1].extend(list(part.coords)[1:])
            else:
                paths.append(list(part.coords))
            last_end = offset + high
        offset += edge.length
    return [LineString(path) for path in paths]
