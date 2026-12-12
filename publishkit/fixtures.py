"""Deterministic source fixtures for the DE-280 publish verification.

``short_sample`` is the compact acceptance scene named in the task:

* ``coast-main`` crosses the projection seam X=0 and has an edge that is
  exactly horizontal in the source plane (the step shore at Y=-16);
* ``coast:lake-small`` is a narrow inner ring next to that shore — it snaps to
  a line on the coarse z=1 grid (local hole degeneration) but is a real hole
  at z=2;
* ``island-pin`` is an independent island feature beside the hole cluster, so
  ring identity and feature identity must never be merged;
* ``island-zero`` is a source object whose ring has zero area already in the
  source (collinear vertices) and must be removed as a whole item at every
  level;
* ``island-sliver`` is a genuinely thin but non-zero-area island that collapses
  to a line at z=1 (whole-feature removal at coarse resolution) and survives at
  z=2;
* zooms 1 (coarse, extent 256) and 2 (fine, extent 1024) are the adjacent
  high/low levels.

The coordinate choices are grid-aligned on purpose so the correct pipeline is
exact and any seam/rounding discrepancy is attributable to the pipeline, not to
fixture noise.
"""

from __future__ import annotations

from publishkit.model import SourceDataset, SourceFeature, SourceRing

SHORT_BOUNDS = (-64.0, -64.0, 64.0, 64.0)

# Coarse level: 2x2 tiles over the world, extent 256 -> 4 grid units/source.
SHORT_ZOOM_COARSE = 1
SHORT_EXTENT_COARSE = 256
# Fine adjacent level: 4x4 tiles, extent 1024 -> 32 grid units/source.
SHORT_ZOOM_FINE = 2
SHORT_EXTENT_FINE = 1024
SHORT_OVERLAP_SOURCE = 0.5

COAST_OUTER = (
    (-48.0, -40.0),
    (48.0, -40.0),
    (48.0, -8.0),
    (16.0, -8.0),
    (16.0, -16.0),
    (-16.0, -16.0),  # horizontal shore edge from (16,-16) to (-16,-16), crosses X=0
    (-16.0, -8.0),
    (-48.0, -8.0),
)

# 0.1 wide x 2.0 tall narrow lake just south of the horizontal shore, X<0.
LAKE_SMALL = (
    (-3.05, -19.5),
    (-2.95, -19.5),
    (-2.95, -17.5),
    (-3.05, -17.5),
)

# Independent small island in the bay just north of the horizontal shore,
# aligned with the lake cluster (a separate feature, never a ring of the coast).
ISLAND_PIN = (
    (-4.0, -13.5),
    (-2.0, -13.5),
    (-2.0, -11.5),
    (-4.0, -11.5),
)

# Source object with only zero area: a collinear ring (duplicated vertex).
ISLAND_ZERO = (
    (8.0, -34.0),
    (20.0, -34.0),
    (20.0, -34.0),
    (8.0, -34.0),
)

# Thin sliver with real (if tiny) source area: 12 x 0.1.
ISLAND_SLIVER = (
    (8.0, -24.0),
    (20.0, -24.0),
    (20.0, -23.9),
    (8.0, -23.9),
)


def build_short_sample() -> SourceDataset:
    coast = SourceFeature(
        source_id="coast-main",
        kind="coast",
        rings=[
            SourceRing(ring_id="coast:outer", points=COAST_OUTER, role="exterior"),
            SourceRing(ring_id="coast:lake-small", points=LAKE_SMALL, role="hole"),
        ],
        properties={"label": "seam coast with narrow lake"},
    )
    island_pin = SourceFeature(
        source_id="island-pin",
        kind="island",
        rings=[SourceRing(ring_id="island-pin:outer", points=ISLAND_PIN, role="exterior")],
        properties={"label": "independent island beside the lake"},
    )
    island_zero = SourceFeature(
        source_id="island-zero",
        kind="zero_island",
        rings=[SourceRing(ring_id="island-zero:line", points=ISLAND_ZERO, role="exterior")],
        properties={"label": "source object with zero area only"},
    )
    island_sliver = SourceFeature(
        source_id="island-sliver",
        kind="island",
        rings=[SourceRing(ring_id="island-sliver:outer", points=ISLAND_SLIVER, role="exterior")],
        properties={"label": "thin island collapsing to a line at coarse grid"},
    )
    return SourceDataset(
        name="short-seam-sample",
        bounds=SHORT_BOUNDS,
        features=[coast, island_pin, island_zero, island_sliver],
    )


# --- Larger face lattice for the incremental / performance scenario ---------
# 16x16 square faces of size 6 tile a 96x96 world exactly; at zoom 2 the
# pyramid is 4x4 tiles with tile span 24 (4 faces per tile edge).  The chosen
# changed face (i=j=6) sits strictly inside tile (2,1,2) and touches no shared
# tile boundary even after the 0.5-source-unit overlap pad.

PERF_BOUNDS = (-48.0, -48.0, 48.0, 48.0)
PERF_GRID_N = 16
PERF_FACE_SIZE = 6.0
PERF_ZOOM = 2
PERF_EXTENT = 4096
PERF_CHANGED_I = 6
PERF_CHANGED_J = 6


def build_perf_dataset(*, changed: bool = False) -> SourceDataset:
    """64x64 lattice of square source faces (4096 actual faces).

    With ``changed=True`` the interior face ``face-30-30`` (which touches no
    tile boundary at z=4) is replaced by four 3x3 sub-faces (a zoom-in
    refinement).  The union bounds are unchanged, so the republish scope is
    exactly one tile.
    """
    features: list[SourceFeature] = []
    minx, miny, _, _ = PERF_BOUNDS
    for i in range(PERF_GRID_N):
        for j in range(PERF_GRID_N):
            if changed and i == PERF_CHANGED_I and j == PERF_CHANGED_J:
                continue
            x0 = minx + i * PERF_FACE_SIZE
            y0 = miny + j * PERF_FACE_SIZE
            s = PERF_FACE_SIZE
            ring = (
                (x0, y0),
                (x0 + s, y0),
                (x0 + s, y0 + s),
                (x0, y0 + s),
            )
            features.append(
                SourceFeature(
                    source_id=f"face-{i:02d}-{j:02d}",
                    kind="face",
                    rings=[SourceRing(ring_id=f"face-{i:02d}-{j:02d}:outer", points=ring)],
                )
            )
    if changed:
        i = PERF_CHANGED_I
        j = PERF_CHANGED_J
        x0 = minx + i * PERF_FACE_SIZE
        y0 = miny + j * PERF_FACE_SIZE
        sub = PERF_FACE_SIZE / 2
        for di in range(2):
            for dj in range(2):
                sx = x0 + di * sub
                sy = y0 + dj * sub
                ring = (
                    (sx, sy),
                    (sx + sub, sy),
                    (sx + sub, sy + sub),
                    (sx, sy + sub),
                )
                features.append(
                    SourceFeature(
                        source_id=f"face-{i:02d}-{j:02d}-sub{di}{dj}",
                        kind="face-refined",
                        rings=[SourceRing(ring_id=f"face-{i:02d}-{j:02d}-sub{di}{dj}:outer", points=ring)],
                    )
                )
    return SourceDataset(name="perf-face-lattice", bounds=PERF_BOUNDS, features=features)


def changed_face_bounds() -> tuple[float, float, float, float]:
    """Bounds of the refined interior face (same before/after refinement)."""
    minx, miny, _, _ = PERF_BOUNDS
    x0 = minx + PERF_CHANGED_I * PERF_FACE_SIZE
    y0 = miny + PERF_CHANGED_J * PERF_FACE_SIZE
    return x0, y0, x0 + PERF_FACE_SIZE, y0 + PERF_FACE_SIZE
