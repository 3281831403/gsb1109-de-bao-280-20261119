"""Tile pyramid and shared global integer grid for the publish workbench.

The sample world is a square canonical map plane with Y pointing *up* (map
north).  A zoom ``z`` splits it into ``2**z`` columns and rows; tile
coordinates follow the usual slippy convention ``(z, x, y)`` with ``y = 0`` at
the top (screen).  Every tile at a zoom shares one global MVT grid: tile
``(x, y)`` covers global grid columns ``[x*E, (x+1)*E]`` and screen rows
``[y*E, (y+1)*E]``.  Mapping source points into that shared grid *before*
subtracting a tile origin is what makes a seam vertex round to the same global
integer in both neighbouring tiles (left tile sees local ``E``, right tile
sees local ``0``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass


def snap_grid(value: float) -> int:
    """Deterministic half-up snapping onto the global integer grid."""
    return int(math.floor(float(value) + 0.5))


@dataclass(frozen=True)
class TileRef:
    z: int
    x: int
    y: int  # slippy / screen row, 0 = top

    def as_path(self) -> str:
        return f"{self.z}/{self.x}/{self.y}.pbf"

    def key(self) -> tuple[int, int, int]:
        return (self.z, self.x, self.y)


@dataclass(frozen=True)
class TileScheme:
    minx: float
    miny: float
    maxx: float
    maxy: float
    zoom: int
    extent: int = 4096
    overlap_source: float = 0.5

    def __post_init__(self) -> None:
        if self.maxx <= self.minx or self.maxy <= self.miny:
            raise ValueError("world bounds must have positive width and height")
        if self.extent <= 0:
            raise ValueError("extent must be positive")
        if self.zoom < 0:
            raise ValueError("zoom must be >= 0")

    @property
    def n(self) -> int:
        return 1 << self.zoom

    @property
    def width(self) -> float:
        return self.maxx - self.minx

    @property
    def height(self) -> float:
        return self.maxy - self.miny

    @property
    def span_x(self) -> float:
        return self.width / self.n

    @property
    def span_y(self) -> float:
        return self.height / self.n

    @property
    def scale_x(self) -> float:
        """Global grid units per source X unit."""
        return self.n * self.extent / self.width

    @property
    def scale_y(self) -> float:
        return self.n * self.extent / self.height

    def to_global(self, x: float, y: float) -> tuple[float, float]:
        """Canonical Y-up source point -> continuous global grid (Y-up row)."""
        gx = (x - self.minx) * self.scale_x
        gy_up = (y - self.miny) * self.scale_y
        return gx, gy_up

    def slippy_y_to_yup_row(self, y: int) -> int:
        return self.n - 1 - y

    def tile_source_bounds(self, ref: TileRef) -> tuple[float, float, float, float]:
        """Canonical Y-up source bounds of tile ``ref`` (no overlap)."""
        sx = self.span_x
        sy = self.span_y
        x0 = self.minx + ref.x * sx
        x1 = x0 + sx
        y_up_row = self.slippy_y_to_yup_row(ref.y)
        y0 = self.miny + y_up_row * sy
        y1 = y0 + sy
        return x0, y0, x1, y1

    def tile_grid_rect(self, ref: TileRef, *, overlap_grid: float | None = None) -> tuple[float, float, float, float]:
        """Clip rectangle in continuous global grid coordinates.

        Returns ``(gx0, gy_up0, gx1, gy_up1)`` with Y measured from the world
        bottom (Y-up).  The tile's own edges sit at integer multiples of
        ``extent``; the overlap expands the rect by ``overlap_grid`` units.
        """
        if overlap_grid is None:
            overlap_grid = self.overlap_source * self.scale_x
        ty_up = self.slippy_y_to_yup_row(ref.y)
        gx0 = ref.x * self.extent - overlap_grid
        gx1 = (ref.x + 1) * self.extent + overlap_grid
        gy0 = ty_up * self.extent - overlap_grid
        gy1 = (ty_up + 1) * self.extent + overlap_grid
        return gx0, gy0, gx1, gy1

    def global_to_local_yup(self, gx: float, gy_up: float, ref: TileRef) -> tuple[int, int]:
        """Snap a global grid point and convert to tile-local Y-up integers."""
        sx = snap_grid(gx) - ref.x * self.extent
        sy = snap_grid(gy_up) - self.slippy_y_to_yup_row(ref.y) * self.extent
        return sx, sy

    def local_yup_to_stored(self, u: int, v: int, y_axis: str) -> tuple[int, int]:
        """Convert tile-local Y-up integer ``(u, v)`` to stored MVT coords.

        ``y_axis="yup"`` is the standard library path (encoder flips Y);
        ``"ydown"`` is the no-flip path where the caller supplies Y-down
        local coordinates.  Both yield the same stored screen coordinates for
        the same physical point.
        """
        if y_axis == "yup":
            return u, self.extent - v
        if y_axis == "ydown":
            return u, self.extent - v
        raise ValueError(f"unknown y_axis {y_axis!r}")

    def all_tiles(self) -> list[TileRef]:
        return [TileRef(self.zoom, x, y) for y in range(self.n) for x in range(self.n)]

    def tiles_intersecting_bounds(
        self, bounds: tuple[float, float, float, float], *, overlap_source: float | None = None
    ) -> list[TileRef]:
        """Independent range math: tiles whose (possibly expanded) rect hits.

        Used by the incremental republish accounting and by the verifier to
        recompute the expected republish range without asking the publisher.
        """
        minx, miny, maxx, maxy = bounds
        pad = self.overlap_source if overlap_source is None else overlap_source
        minx -= pad
        miny -= pad
        maxx += pad
        maxy += pad
        sx = self.span_x
        sy = self.span_y
        x0 = max(0, math.floor((minx - self.minx) / sx))
        x1 = min(self.n - 1, math.floor((maxx - self.minx - 1e-12) / sx))
        # Y-up rows then map to slippy rows.
        yu0 = max(0, math.floor((miny - self.miny) / sy))
        yu1 = min(self.n - 1, math.floor((maxy - self.miny - 1e-12) / sy))
        refs: list[TileRef] = []
        for yu in range(yu0, yu1 + 1):
            y_slippy = self.n - 1 - yu
            for x in range(x0, x1 + 1):
                refs.append(TileRef(self.zoom, x, y_slippy))
        return sorted(refs, key=lambda r: r.key())
