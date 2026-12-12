"""Integer-grid degeneration handling for encoded polygons.

A polygon source can be perfectly valid in floating point but collapse on the
MVT integer grid:

* an *exterior* ring may become a line/point (twice-signed area ``0``) — the
  whole feature then has no area in the tile and must not be published as a
  ``POLYGON`` feature;
* an *interior* ring may collapse while its exterior stays valid — only that
  hole is a locally degenerated part and should be dropped, keeping the outer
  polygon and the remaining holes.

The MVT command stream itself can still carry such zero-area rings (the
encoder only skips coordinates that repeat exactly); some readers silently
ignore them while others rasterize a line or leave a seam-like artifact.  This
module classifies rings on the same integer grid the encoder writes and lets
the encoder drop the degenerate parts before serializing.
"""

from __future__ import annotations

from shapely.geometry import MultiPolygon, Polygon
from shapely.geometry.base import BaseGeometry


def snap_int(value: float) -> int:
    """Snap one coordinate to the integer grid with deterministic rounding."""
    return int(round(float(value)))


def ring_area2(points) -> int:
    """Twice the signed shoelace area of a ring of ``(x, y)`` coordinates."""
    total = 0
    n = len(points)
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        total += x1 * y2 - x2 * y1
    return total


def snapped_ring_coords(coords) -> list[tuple[int, int]]:
    """Return integer-snapped ring vertices without a repeated closing point."""
    snapped = [(snap_int(x), snap_int(y)) for x, y in coords]
    if len(snapped) > 1 and snapped[0] == snapped[-1]:
        snapped.pop()
    # Drop consecutive duplicate vertices (the encoder drops zero deltas too).
    deduped: list[tuple[int, int]] = []
    for point in snapped:
        if not deduped or deduped[-1] != point:
            deduped.append(point)
    if len(deduped) > 1 and deduped[0] == deduped[-1]:
        deduped.pop()
    return deduped


def ring_is_zero_area(coords) -> bool:
    ring = snapped_ring_coords(coords)
    if len(ring) < 3:
        return True
    return ring_area2(ring) == 0


def clean_polygon(polygon: Polygon) -> Polygon | None:
    """Drop a zero-area exterior or zero-area interior rings.

    Returns ``None`` when the exterior itself is degenerate (the whole polygon
    has no area on the grid).  Degenerate holes are removed individually.
    """
    exterior = snapped_ring_coords(polygon.exterior.coords)
    if len(exterior) < 3 or ring_area2(exterior) == 0:
        return None

    kept_inners = []
    for interior in polygon.interiors:
        ring = snapped_ring_coords(interior.coords)
        if len(ring) >= 3 and ring_area2(ring) != 0:
            kept_inners.append(interior)
    return Polygon(polygon.exterior, kept_inners)


def drop_degenerate_polygon_parts(shape: BaseGeometry) -> BaseGeometry | None:
    """Clean a Polygon/MultiPolygon on the integer grid.

    Zero-area exterior parts are removed as whole items; zero-area inner rings
    are removed as local degenerations.  Returns ``None`` when nothing
    area-bearing remains.  Non-polygon geometries are returned unchanged.
    """
    if shape.geom_type == "Polygon":
        return clean_polygon(shape)

    if shape.geom_type == "MultiPolygon":
        parts = []
        for polygon in shape.geoms:
            cleaned = clean_polygon(polygon)
            if cleaned is not None and not cleaned.is_empty:
                parts.append(cleaned)
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else MultiPolygon(parts)

    return shape
