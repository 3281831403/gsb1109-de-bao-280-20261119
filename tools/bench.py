#!/usr/bin/env python3
"""Public deterministic bench / reference for the seam-tile task.

This module is the stable surface for offline review and for independent
clause checks.  It re-exports the deterministic source fixtures and provides
the *expected fate table* computed directly from the source geometry and the
tile schemes — the oracle the published tiles are reconciled against.

Run the full end-to-end verification with::

    python tools/bench.py verify
    python tools/bench.py fate

The heavy lifting (publishing, independent wire reader, Pillow rendering,
pixel metrics, incremental accounting) lives in :mod:`publishkit`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from publishkit.fixtures import (  # noqa: E402
    SHORT_EXTENT_COARSE,
    SHORT_EXTENT_FINE,
    SHORT_OVERLAP_SOURCE,
    SHORT_ZOOM_COARSE,
    SHORT_ZOOM_FINE,
    build_short_sample,
)
from publishkit.grid import TileScheme  # noqa: E402

SHORT_LEVELS = (
    (SHORT_ZOOM_COARSE, SHORT_EXTENT_COARSE),
    (SHORT_ZOOM_FINE, SHORT_EXTENT_FINE),
)

# The acceptance topology, stated as data so a clause verifier can import it.
EXPECTED_FATE_TABLE = {
    "coast-main": {
        "kind": "coast",
        "crosses_projection_seam": True,
        "horizontal_edge_global_row_z1": 192,
        "horizontal_edge_global_x_range_z1": [192, 320],
        "present_z1": True,
        "present_z2": True,
        "holes": {
            "coast:lake-small": {
                "fate_z1": "locally_degenerated_ring_dropped",
                "fate_z2": "survives_as_hole",
            },
        },
    },
    "island-pin": {
        "kind": "island",
        "beside": "coast:lake-small cluster",
        "present_z1": True,
        "present_z2": True,
    },
    "island-zero": {
        "kind": "zero_island",
        "source_area": 0.0,
        "fate": "whole_feature_removed_at_every_level_and_orientation",
        "present_z1": False,
        "present_z2": False,
    },
    "island-sliver": {
        "kind": "island",
        "source_area": 1.2,
        "fate_z1": "whole_feature_removed_grid_collapse",
        "fate_z2": "survives",
        "present_z1": False,
        "present_z2": True,
    },
}

# Coarse seam pair (slippy coordinates, Y=0 top).
SEAM_TILES_Z1 = ((1, 0, 1), (1, 1, 1))
BLANK_TILES_Z1 = ((1, 0, 0), (1, 1, 0))
# Interior incremental edit target for the 16x16 perf lattice.
INCREMENTAL_TARGET = (2, 1, 2)


def short_schemes():
    ds = build_short_sample()
    return [TileScheme(*ds.bounds, zoom=z, extent=e, overlap_source=SHORT_OVERLAP_SOURCE) for z, e in SHORT_LEVELS]


def reference_fate_table() -> dict:
    """Compute tile presence from source bounds with the scheme range math."""
    ds = build_short_sample()
    table: dict[str, dict] = {}
    for z, extent in SHORT_LEVELS:
        scheme = TileScheme(*ds.bounds, zoom=z, extent=extent, overlap_source=SHORT_OVERLAP_SOURCE)
        for feature in ds.features:
            xs = [p[0] for ring in feature.rings for p in ring.points]
            ys = [p[1] for ring in feature.rings for p in ring.points]
            refs = scheme.tiles_intersecting_bounds((min(xs), min(ys), max(xs), max(ys)))
            table.setdefault(feature.source_id, {})[f"z{z}_intersects"] = [list(r.key()) for r in refs]
    table["_expected"] = EXPECTED_FATE_TABLE
    return table


def main(argv: list[str] | None = None) -> int:
    argv = argv or sys.argv[1:]
    command = argv[0] if argv else "verify"
    if command == "fate":
        print(json.dumps(reference_fate_table(), indent=2, ensure_ascii=False))
        return 0
    if command == "verify":
        from publishkit.verify import main as verify_main

        return verify_main(argv[1:])
    if command == "samples":
        ds = build_short_sample()
        print(json.dumps(ds.geojson(), indent=2, ensure_ascii=False))
        return 0
    print(f"unknown command {command!r}; use: verify | fate | samples", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
