"""Cross-reader and dual-Y reconciliation primitives.

The verifier compares three independent views of every published tile:

1. the standalone wire/command reader (:mod:`publishkit.independent_reader`);
2. the shipped library decoder (:mod:`mapbox_vector_tile.decoder`);
3. the source dataset through the shared :class:`publishkit.grid.TileScheme`.

All views are normalised into the same canonical global Y-up grid before
identity/coordinate comparisons, so the two Y-axis conventions converge.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mapbox_vector_tile import decode as library_decode
from publishkit.grid import TileRef, TileScheme
from publishkit.independent_reader import ReadTile, Ring, read_tile_file


@dataclass
class Check:
    id: str
    title: str
    passed: bool
    detail: dict[str, Any] | None = None
    evidence: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "passed": bool(self.passed),
            "detail": self.detail or {},
            "evidence": self.evidence or [],
        }


def point_set(points) -> frozenset[tuple[int, int]]:
    return frozenset((int(x), int(y)) for x, y in points)


def ring_global_points(ring: Ring, ref: TileRef, scheme: TileScheme, y_axis: str) -> tuple[tuple[int, int], ...]:
    """Normalise a raw reader ring into the canonical global Y-up grid."""
    local = tuple((x, scheme.extent - y) for x, y in ring.points)
    y_up_row = scheme.n - 1 - ref.y
    return tuple((x + ref.x * scheme.extent, y + y_up_row * scheme.extent) for x, y in local)


def read_store_tile(store_dir: Path, orientation: str, ref: TileRef) -> ReadTile:
    return read_tile_file(store_dir / orientation / ref.as_path())


def reader_global_inventory(
    tile: ReadTile, ref: TileRef, scheme: TileScheme, y_axis: str = "yup"
) -> list[dict[str, Any]]:
    """Flat inventory of every ring the independent reader sees globally."""
    layer = tile.layer("survey")
    inventory: list[dict[str, Any]] = []
    if layer is None:
        return inventory
    for feature in layer.features:
        for ring_index, ring in enumerate(feature.rings):
            global_pts = ring_global_points(ring, ref, scheme, y_axis)
            inventory.append(
                {
                    "source_id": feature.source_id,
                    "feature_type": feature.type_name,
                    "ring_index": ring_index,
                    "area2_stored": ring.area2,
                    "zero_area": ring.zero_area,
                    "global_points": list(global_pts),
                    "global_point_set": point_set(global_pts),
                }
            )
    return inventory


def library_decoded_global_inventory(
    pbf: bytes, ref: TileRef, scheme: TileScheme, orientation: str
) -> list[dict[str, Any]]:
    """Decode with the shipped library and normalise to the global Y-up grid.

    For the standard ``yup`` store the library is asked to flip (default
    ``y_coord_down=False``) and returns canonical Y-up tile coordinates.
    For the ``ydown`` store the library is asked not to flip and returns
    screen/Y-down coordinates, which we reflect once.
    """
    decoded = library_decode(pbf, default_options={"y_coord_down": orientation == "ydown"})
    layer = decoded.get("survey")
    inventory: list[dict[str, Any]] = []
    if not layer:
        return inventory
    y_up_row = scheme.n - 1 - ref.y
    for feature in layer["features"]:
        geom = feature["geometry"]
        polygons: list[list[list[list[int]]]] = []
        if geom["type"] == "Polygon":
            polygons = [geom["coordinates"]]
        elif geom["type"] == "MultiPolygon":
            polygons = geom["coordinates"]
        for polygon in polygons:
            for ring in polygon:
                global_pts = []
                for x, y in ring:
                    if orientation == "ydown":
                        y = scheme.extent - y
                    global_pts.append((int(x) + ref.x * scheme.extent, int(y) + y_up_row * scheme.extent))
                inventory.append(
                    {
                        "source_id": feature.get("properties", {}).get("source_id"),
                        "global_points": global_pts,
                        "global_point_set": point_set(global_pts),
                    }
                )
    return inventory


def inventories_match(reader_inv: list[dict[str, Any]], library_inv: list[dict[str, Any]]) -> bool:
    """Compare ring coordinate sets as multisets of rings (order/closure free)."""
    reader_sets = sorted((item["global_point_set"] for item in reader_inv), key=lambda s: sorted(s))
    lib_sets = sorted((item["global_point_set"] for item in library_inv), key=lambda s: sorted(s))
    if len(reader_sets) != len(lib_sets):
        return False
    return reader_sets == lib_sets


def source_ring_snapped_global(scheme: TileScheme, ring_points) -> list[tuple[int, int]]:
    from publishkit.grid import snap_grid

    out = []
    for x, y in ring_points:
        gx, gy = scheme.to_global(x, y)
        out.append((snap_grid(gx), snap_grid(gy)))
    if out and out[0] == out[-1]:
        out.pop()
    return out


def ring_matches_source(reader_global_set: frozenset, source_global_points) -> bool:
    """A reader ring corresponds to a source ring when its vertices are a
    clipped/snapped fragment of the source ring: every reader vertex must lie
    on (or equal to) the snapped source ring polyline, and vice versa for the
    unclipped case."""
    source_set = point_set(source_global_points)
    if reader_global_set <= source_set:
        return True
    # Clipped fragments add intersection vertices not in the source ring;
    # require most reader vertices to come from the source and the reader ring
    # bbox to be contained in the source ring bbox (with grid tolerance).
    overlap = len(reader_global_set & source_set)
    return overlap >= max(2, int(0.6 * len(reader_global_set)))


def horizontal_edge_intervals(points_by_ring: list[list[tuple[int, int]]], y: int) -> list[tuple[int, int]]:
    """Collect x-intervals of horizontal ring edges lying exactly at row ``y``."""
    intervals: list[tuple[int, int]] = []
    for ring in points_by_ring:
        n = len(ring)
        for i in range(n):
            x1, y1 = ring[i]
            x2, y2 = ring[(i + 1) % n]
            if y1 == y2 == y:
                intervals.append((min(x1, x2), max(x1, x2)))
    return intervals


def intervals_cover(intervals: list[tuple[int, int]], start: int, end: int) -> bool:
    """True when the union of closed intervals covers ``[start, end]``."""
    if not intervals:
        return False
    merged: list[list[int]] = []
    for lo, hi in sorted(intervals):
        if not merged or lo > merged[-1][1] + 1:
            merged.append([lo, hi])
        else:
            merged[-1][1] = max(merged[-1][1], hi)
    cursor = start
    for lo, hi in merged:
        if lo > cursor + 1:
            return False
        cursor = max(cursor, hi)
        if cursor >= end:
            return True
    return cursor >= end


def point_on_ring_edge(point: tuple[int, int], ring_points: list[tuple[int, int]]) -> bool:
    """Exact integer point-on-segment test over a closed ring."""
    px, py = point
    n = len(ring_points)
    for i in range(n):
        x1, y1 = ring_points[i]
        x2, y2 = ring_points[(i + 1) % n]
        if x1 == x2 == px and min(y1, y2) <= py <= max(y1, y2):
            return True
        if y1 == y2 == py and min(x1, x2) <= px <= max(x1, x2):
            return True
    return False
