"""Incremental republish scenario.

A 32x32 lattice of source faces is published at zoom 3.  One interior face
that touches no tile boundary is refined into four sub-faces (a zoom-in
edit).  The workbench must:

* derive the expected republish tile range independently from the changed
  face bounds and the tile scheme;
* rebuild exactly those tiles in the live store;
* leave every other tile byte-identical;
* report elapsed time, Python/process peak memory and the actual number of
  source faces intersecting the republished tile (so cost can be checked
  against affected area and face count).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from shapely.geometry import box as shapely_box

from publishkit.fixtures import (
    PERF_EXTENT,
    PERF_ZOOM,
    build_perf_dataset,
    changed_face_bounds,
)
from publishkit.grid import TileScheme
from publishkit.metrics import measure
from publishkit.publisher import TilePublisher, update_store_manifest


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot_store_hashes(store_dir: Path) -> dict[str, str]:
    if not store_dir.exists():
        return {}
    return {str(p.relative_to(store_dir)): sha256_file(p) for p in store_dir.rglob("*.pbf")}


def count_faces_in_tile_source_space(dataset, scheme: TileScheme, ref, *, pad: float) -> dict[str, int]:
    """Independent face count using source-space boxes (not the grid planner)."""
    x0, y0, x1, y1 = scheme.tile_source_bounds(ref)
    rect = shapely_box(x0 - pad, y0 - pad, x1 + pad, y1 + pad)
    intersecting = 0
    written_area = 0.0
    ids: list[str] = []
    for feature in dataset.features:
        geom = _feature_shapely(feature)
        if not geom.intersection(rect).is_empty:
            intersecting += 1
            ids.append(feature.source_id)
            written_area += float(geom.area)
    return {"intersecting_faces": intersecting, "source_area_sum": round(written_area, 6), "ids": ids}


def _feature_shapely(feature):
    from shapely.geometry import Polygon

    rings = [[list(p) for p in ring.closed()] for ring in feature.rings]
    return Polygon(rings[0], rings[1:])


def run_incremental_scenario(out_root: str | Path, *, overlap_source: float = 0.5) -> dict[str, Any]:
    out_root = Path(out_root)
    perf_dir = out_root / "perf"
    perf_dir.mkdir(parents=True, exist_ok=True)

    ds_v1 = build_perf_dataset(changed=False)
    ds_v2 = build_perf_dataset(changed=True)
    bounds = changed_face_bounds()

    publisher_v1 = TilePublisher(ds_v1, perf_dir)
    scheme = publisher_v1.scheme(PERF_ZOOM, PERF_EXTENT, overlap_source)

    # 1) Full baseline publish of the v1 lattice into the live store.
    with measure() as baseline_meter:
        publisher_v1.publish_matrix(
            [(PERF_ZOOM, PERF_EXTENT)],
            ["yup"],
            store_name="store",
            order="sequential",
            overlap_source=overlap_source,
        )
    hashes_before = snapshot_store_hashes(perf_dir / "store")

    # 2) Independent expected scope from the changed face bounds.
    expected_refs = scheme.tiles_intersecting_bounds(bounds, overlap_source=overlap_source)
    expected_paths = sorted(f"yup/{ref.as_path()}" for ref in expected_refs)

    # 3) Incremental republish of exactly the affected refs from v2.
    publisher_v2 = TilePublisher(ds_v2, perf_dir)
    with measure() as inc_meter:
        records = publisher_v2.republish_refs(ds_v2, scheme, expected_refs, orientation="yup", store_name="store")
    update_store_manifest(perf_dir / "store", records)
    hashes_after = snapshot_store_hashes(perf_dir / "store")

    changed_paths = sorted(path for path, h in hashes_after.items() if hashes_before.get(path) != h)
    added_paths = sorted(set(hashes_after) - set(hashes_before))
    unchanged_paths = sorted(path for path in hashes_after if hashes_before.get(path) == hashes_after[path])

    # 4) Independent face/area accounting for the republished tile.
    face_accounting = [
        {
            "tile": ref.as_path(),
            **count_faces_in_tile_source_space(ds_v2, scheme, ref, pad=overlap_source),
        }
        for ref in expected_refs
    ]
    target_record = records[0] if records else None
    manifest_face_count = target_record.feature_count if target_record else 0

    # 5) Full v2 republish into a separate store for scale comparison and
    #    byte-equality of the affected tile.
    full_publisher = TilePublisher(ds_v2, perf_dir)
    with measure() as full_meter:
        full_manifest = full_publisher.publish_matrix(
            [(PERF_ZOOM, PERF_EXTENT)],
            ["yup"],
            store_name="store_full_v2",
            order="sequential",
            overlap_source=overlap_source,
        )
    target_rel = expected_paths[0] if expected_paths else None
    incremental_bytes = (perf_dir / "store" / target_rel).read_bytes() if target_rel else b""
    full_bytes = (perf_dir / "store_full_v2" / target_rel).read_bytes() if target_rel else b""

    changed_area = (bounds[2] - bounds[0]) * (bounds[3] - bounds[1])
    report = {
        "scenario": "interior-face-zoom-incremental",
        "zoom": PERF_ZOOM,
        "extent": PERF_EXTENT,
        "overlap_source": overlap_source,
        "dataset_faces_before": len(ds_v1.features),
        "dataset_faces_after": len(ds_v2.features),
        "changed_face_bounds": list(bounds),
        "changed_area_source2": changed_area,
        "refined_subfaces": 4,
        "expected_republish_tiles": [ref.key() for ref in expected_refs],
        "expected_republish_paths": expected_paths,
        "actual_changed_tile_paths": changed_paths,
        "added_tile_paths": added_paths,
        "unchanged_tile_count": len(unchanged_paths),
        "total_tile_files": len(hashes_after),
        "scope_exact": changed_paths == expected_paths and not added_paths,
        "all_other_tiles_unchanged": all(hashes_before.get(p) == hashes_after[p] for p in unchanged_paths)
        and len(changed_paths) == len(expected_paths),
        "affected_tile_reader_feature_count": manifest_face_count,
        "independent_face_accounting": face_accounting,
        "incremental": {
            "elapsed_s": round(inc_meter.elapsed_s, 4),
            "tracemalloc_peak_kb": inc_meter.tracemalloc_peak_kb,
            "process_maxrss_kb": inc_meter.process_maxrss_kb,
        },
        "full_baseline_v1": {
            "elapsed_s": round(baseline_meter.elapsed_s, 4),
            "tracemalloc_peak_kb": baseline_meter.tracemalloc_peak_kb,
            "process_maxrss_kb": baseline_meter.process_maxrss_kb,
            "tile_count": len(hashes_before),
        },
        "full_v2": {
            "elapsed_s": round(full_meter.elapsed_s, 4),
            "tracemalloc_peak_kb": full_meter.tracemalloc_peak_kb,
            "process_maxrss_kb": full_meter.process_maxrss_kb,
            "tile_count": full_manifest["tile_count"],
        },
        "incremental_target_matches_full_v2_bytes": incremental_bytes == full_bytes,
        "incremental_time_fraction_of_full": (
            round(inc_meter.elapsed_s / full_meter.elapsed_s, 4) if full_meter.elapsed_s > 0 else None
        ),
    }
    (perf_dir / "incremental_report.json").write_text(json.dumps(report, indent=2, sort_keys=True))
    return report
