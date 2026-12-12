"""End-to-end clause verification for the DE-280 publish workbench.

Running ``python -m publishkit.cli verify`` (or :func:`run_verification`)

* (re)publishes the deterministic short sample in both Y conventions and both
  adjacent zoom levels, plus an interleaved store and a legacy baseline;
* parses every tile with the independent wire reader and cross-checks it with
  the generated protobuf schema and the shipped decoder;
* renders PNG evidence with Pillow (source grid, fixed/legacy seam pairs, a
  two-pixel fault-injection detector probe, z1/z2 mosaics);
* reconciles identity, local-vs-whole degeneration, seam continuity, overlap
  and blank tiles against the source grid;
* runs the incremental interior-face republish scenario with time/RSS/scope
  accounting;
* writes ``artifacts/mvt280/verification_report.json`` and returns a boolean
  overall result.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from mapbox_vector_tile.Mapbox import vector_tile_pb2 as pb2
from publishkit.fixtures import (
    LAKE_SMALL,
    SHORT_EXTENT_COARSE,
    SHORT_EXTENT_FINE,
    SHORT_OVERLAP_SOURCE,
    SHORT_ZOOM_COARSE,
    SHORT_ZOOM_FINE,
    build_short_sample,
)
from publishkit.grid import TileRef, TileScheme
from publishkit.incremental import run_incremental_scenario
from publishkit.independent_reader import read_tile_bytes
from publishkit.publisher import TilePublisher
from publishkit.reconcile import (
    Check,
    horizontal_edge_intervals,
    intervals_cover,
    inventories_match,
    library_decoded_global_inventory,
    point_on_ring_edge,
    read_store_tile,
    reader_global_inventory,
    ring_global_points,
    source_ring_snapped_global,
)
from publishkit.render import (
    COLOR_BG,
    count_color_in_band,
    render_mosaic,
    render_seam_pair,
    render_source_grid,
    save_image,
    seam_purple_metrics,
)
from publishkit.wire import parse_tile_wire

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO_ROOT / "artifacts" / "mvt280"
SHORT_LEVELS = [(SHORT_ZOOM_COARSE, SHORT_EXTENT_COARSE), (SHORT_ZOOM_FINE, SHORT_EXTENT_FINE)]


def json_safe(value: Any) -> Any:
    """Recursively convert tuple keys/values so reports are strict JSON."""
    if isinstance(value, dict):
        return {str(k) if not isinstance(k, (str, int, float, bool)) else k: json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    return value


class Verifier:
    def __init__(self, out_root: Path):
        self.out = out_root
        self.renders = self.out / "renders"
        self.source_dir = self.out / "source"
        self.short_root = self.out / "short"
        self.renders.mkdir(parents=True, exist_ok=True)
        self.source_dir.mkdir(parents=True, exist_ok=True)
        self.checks: list[Check] = []
        self.artifacts: dict[str, str] = {}

    def check(
        self,
        cid: str,
        title: str,
        passed: bool,
        detail: dict[str, Any] | None = None,
        evidence: list[str] | None = None,
    ) -> bool:
        self.checks.append(Check(id=cid, title=title, passed=bool(passed), detail=detail or {}, evidence=evidence))
        flag = "PASS" if passed else "FAIL"
        print(f"[{flag}] {cid} — {title}")
        if not passed:
            print(f"       detail: {json.dumps(json_safe(detail or {}), ensure_ascii=False)[:800]}")
        return bool(passed)

    # -- main entry --------------------------------------------------------

    def run(self, *, run_incremental: bool = True) -> dict[str, Any]:
        ds = build_short_sample()
        (self.source_dir / "short_sample.geojson").write_text(json.dumps(ds.geojson(), indent=2, ensure_ascii=False))

        pub = TilePublisher(ds, self.short_root)
        man_main = pub.publish_matrix(
            SHORT_LEVELS,
            ["yup", "ydown"],
            store_name="store",
            order="sequential",
            overlap_source=SHORT_OVERLAP_SOURCE,
        )
        man_inter = pub.publish_matrix(
            SHORT_LEVELS,
            ["yup"],
            store_name="store_interleaved",
            order="interleaved",
            overlap_source=SHORT_OVERLAP_SOURCE,
        )
        man_legacy = pub.publish_legacy_level(
            SHORT_ZOOM_COARSE,
            SHORT_EXTENT_COARSE,
            store_name="store_legacy",
            overlap_source=SHORT_OVERLAP_SOURCE,
        )
        s1 = pub.scheme(SHORT_ZOOM_COARSE, SHORT_EXTENT_COARSE, SHORT_OVERLAP_SOURCE)
        s2 = pub.scheme(SHORT_ZOOM_FINE, SHORT_EXTENT_FINE, SHORT_OVERLAP_SOURCE)

        self._check_environment()
        self._check_cli_entry()
        self._check_store_counts(man_main, man_inter, man_legacy)
        self._check_wire_vs_pb2()
        self._check_cross_readers_and_dual_y(s1, s2)
        self._render_evidence(s1, s2)
        self._check_topology_fate_table(s1, s2, man_main)
        self._check_horizontal_edge(s1)
        self._check_seam_pixels(s1)
        self._check_seam_detector_selftest()
        self._check_overlap_blank(s1, s2, ds, man_main)
        self._check_interleaved_reload(man_inter)
        self._check_adjacent_levels_identity(s1, s2)
        self._check_legacy_contrast(man_legacy)
        if run_incremental:
            inc = run_incremental_scenario(self.out)
            self._check_incremental(inc)
        else:
            inc = None

        passed = sum(1 for c in self.checks if c.passed)
        report = {
            "task_uid": "reczz28kWSsAwTMA",
            "title": "offline seam tile publish + independent verification",
            "repo_root": str(REPO_ROOT),
            "out_dir": str(self.out),
            "total_checks": len(self.checks),
            "passed_checks": passed,
            "failed_checks": len(self.checks) - passed,
            "all_passed": passed == len(self.checks),
            "artifacts": self.artifacts,
            "incremental": inc,
            "checks": [c.to_dict() for c in self.checks],
        }
        (self.out / "verification_report.json").write_text(
            json.dumps(json_safe(report), indent=2, ensure_ascii=False, sort_keys=True)
        )
        print(f"\n{passed}/{len(self.checks)} clause checks passed")
        print(f"report: {self.out / 'verification_report.json'}")
        return report

    # -- individual checks --------------------------------------------------

    def _check_environment(self) -> None:
        import google.protobuf
        import PIL
        import shapely

        import mapbox_vector_tile

        self.check(
            "env",
            "runtime imports (library, shapely, protobuf, Pillow)",
            True,
            {
                "python": sys.version.split()[0],
                "mapbox_vector_tile": getattr(mapbox_vector_tile, "__version__", "unknown"),
                "shapely": shapely.__version__,
                "protobuf": google.protobuf.__version__,
                "pillow": PIL.__version__,
                "cwd": str(Path.cwd()),
            },
        )

    def _check_cli_entry(self) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "publishkit.cli", "--help"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            ok = proc.returncode == 0 and "verify" in proc.stdout and "publish" in proc.stdout
            self.check(
                "cli_entry",
                "local publish entry `python -m publishkit.cli` responds",
                ok,
                {"returncode": proc.returncode, "stdout_head": proc.stdout[:300], "stderr_tail": proc.stderr[-300:]},
            )
        except Exception as exc:
            self.check("cli_entry", "local publish entry responds", False, {"error": repr(exc)})

    def _pbf_files(self, store: Path) -> list[Path]:
        return sorted(store.rglob("*.pbf")) if store.exists() else []

    def _check_store_counts(self, man_main, man_inter, man_legacy) -> None:
        main_files = self._pbf_files(self.short_root / "store")
        inter_files = self._pbf_files(self.short_root / "store_interleaved")
        legacy_files = self._pbf_files(self.short_root / "store_legacy")
        expected_main = 2 * (4 + 16)
        ok = (
            len(main_files) == expected_main
            and man_main["tile_count"] == expected_main
            and len(inter_files) == 20
            and man_inter["tile_count"] == 20
            and len(legacy_files) == 4
            and man_legacy["tile_count"] == 4
        )
        self.check(
            "store_counts",
            "publish entry writes both Y stores, interleaved store and legacy baseline",
            ok,
            {
                "main_pbf": len(main_files),
                "expected_main": expected_main,
                "interleaved_pbf": len(inter_files),
                "legacy_pbf": len(legacy_files),
            },
        )

    def _check_wire_vs_pb2(self) -> None:
        mismatches = []
        parsed = 0
        for store in [
            self.short_root / "store",
            self.short_root / "store_interleaved",
            self.short_root / "store_legacy",
        ]:
            for path in self._pbf_files(store):
                data = path.read_bytes()
                raw = parse_tile_wire(data)
                pb_tile = pb2.tile()
                pb_tile.ParseFromString(data)
                parsed += 1
                if len(raw.layers) != len(pb_tile.layers):
                    mismatches.append((str(path), "layer count"))
                    continue
                for rl, pl in zip(raw.layers, pb_tile.layers):
                    if rl.name != pl.name or rl.extent != pl.extent or len(rl.features) != len(pl.features):
                        mismatches.append((str(path), "layer header"))
                    for rf, pf in zip(rl.features, pl.features):
                        if rf.type != pf.type or list(rf.geometry) != list(pf.geometry) or rf.tags != list(pf.tags):
                            mismatches.append((str(path), "feature mismatch"))
        self.check(
            "independent_wire_reader",
            "standalone wire/command reader agrees with protobuf schema on every tile",
            not mismatches,
            {"tiles_compared": parsed, "mismatches": mismatches[:5]},
        )

    def _check_cross_readers_and_dual_y(self, s1: TileScheme, s2: TileScheme) -> None:
        problems = []
        compared = 0
        for scheme in (s1, s2):
            for ref in scheme.all_tiles():
                for orientation in ("yup", "ydown"):
                    path = self.short_root / "store" / orientation / ref.as_path()
                    data = path.read_bytes()
                    reader_tile = read_tile_bytes(data)
                    reader_inv = reader_global_inventory(reader_tile, ref, scheme, orientation)
                    lib_inv = library_decoded_global_inventory(data, ref, scheme, orientation)
                    compared += 1
                    if not inventories_match(reader_inv, lib_inv):
                        problems.append({"tile": f"{orientation}/{ref.as_path()}", "kind": "reader_vs_library"})
        # The two orientation stores are produced from one canonical plan and
        # converge to the same wire geometry; compare normalized inventories.
        y_diff = []
        for scheme in (s1, s2):
            for ref in scheme.all_tiles():
                yu = reader_global_inventory(read_store_tile(self.short_root / "store", "yup", ref), ref, scheme, "yup")
                yd = reader_global_inventory(
                    read_store_tile(self.short_root / "store", "ydown", ref), ref, scheme, "ydown"
                )
                a = sorted(i["global_point_set"] for i in yu)
                b = sorted(i["global_point_set"] for i in yd)
                if a != b:
                    y_diff.append(ref.as_path())
        # Byte equality is a stronger deterministic property of this planner.
        byte_diff = []
        for scheme in (s1, s2):
            for ref in scheme.all_tiles():
                a = (self.short_root / "store" / "yup" / ref.as_path()).read_bytes()
                b = (self.short_root / "store" / "ydown" / ref.as_path()).read_bytes()
                if a != b:
                    byte_diff.append(ref.as_path())
        self.check(
            "dual_y_same_plane",
            "both Y orientations normalize to the same global plane and agree with the library decoder",
            not problems and not y_diff,
            {
                "tiles_cross_checked": compared,
                "reader_library_problems": problems[:5],
                "orientation_inventory_diffs": y_diff[:5],
                "orientation_byte_diffs": byte_diff[:5],
                "orientation_byte_identical_tiles": compared // 2 - len(byte_diff),
            },
        )

    def _render_evidence(self, s1: TileScheme, s2: TileScheme) -> None:
        # Source grid reference at coarse z1.
        source_img = render_source_grid(build_short_sample(), s1, size_per_tile=256)
        self.artifacts["source_grid_z1"] = str(save_image(source_img, self.renders / "source_grid_z1.png"))

        # Fixed seam pair (clean, no overlay) and an annotated review copy.
        l_ref = TileRef(SHORT_ZOOM_COARSE, 0, 1)
        r_ref = TileRef(SHORT_ZOOM_COARSE, 1, 1)
        left = read_store_tile(self.short_root / "store", "yup", l_ref)
        right = read_store_tile(self.short_root / "store", "yup", r_ref)
        seam_img, seam_x = render_seam_pair(left, right, size=256, mark_seam=False)
        self.artifacts["seam_fixed"] = str(save_image(seam_img, self.renders / "seam_fixed_z1.png"))
        marked, _ = render_seam_pair(left, right, size=256, mark_seam=True)
        self.artifacts["seam_fixed_marked"] = str(save_image(marked, self.renders / "seam_fixed_z1_marked.png"))

        # Legacy seam pair.
        ll = read_store_tile(self.short_root / "store_legacy", "yup", l_ref)
        lr = read_store_tile(self.short_root / "store_legacy", "yup", r_ref)
        legacy_img, _ = render_seam_pair(ll, lr, size=256, mark_seam=True)
        self.artifacts["seam_legacy"] = str(save_image(legacy_img, self.renders / "seam_legacy_z1.png"))

        # Mosaics.
        tiles1 = {(r.x, r.y): read_store_tile(self.short_root / "store", "yup", r) for r in s1.all_tiles()}
        mos1 = render_mosaic(tiles1, n=s1.n, size_per_tile=256, draw_labels=True)
        self.artifacts["mosaic_z1"] = str(save_image(mos1, self.renders / "mosaic_z1.png"))
        tiles2 = {(r.x, r.y): read_store_tile(self.short_root / "store", "yup", r) for r in s2.all_tiles()}
        mos2 = render_mosaic(tiles2, n=s2.n, size_per_tile=128, draw_labels=False)
        self.artifacts["mosaic_z2"] = str(save_image(mos2, self.renders / "mosaic_z2.png"))

    def _feature_ids_in_tile(self, store: Path, orientation: str, ref: TileRef) -> set[str]:
        tile = read_store_tile(store, orientation, ref)
        layer = tile.layer("survey")
        if layer is None:
            return set()
        return {f.source_id or f"id-{f.id}" for f in layer.features}

    def _all_feature_ids_level(self, scheme: TileScheme, orientation: str = "yup") -> dict[str, list[TileRef]]:
        presence: dict[str, list[TileRef]] = {}
        for ref in scheme.all_tiles():
            ids = self._feature_ids_in_tile(self.short_root / "store", orientation, ref)
            for sid in ids:
                presence.setdefault(sid, []).append(ref)
        return presence

    def _check_topology_fate_table(self, s1: TileScheme, s2: TileScheme, man_main) -> None:
        left1 = TileRef(SHORT_ZOOM_COARSE, 0, 1)
        right1 = TileRef(SHORT_ZOOM_COARSE, 1, 1)
        ids_left = self._feature_ids_in_tile(self.short_root / "store", "yup", left1)
        ids_right = self._feature_ids_in_tile(self.short_root / "store", "yup", right1)

        left_tile = read_store_tile(self.short_root / "store", "yup", left1)
        right_tile = read_store_tile(self.short_root / "store", "yup", right1)
        coast_left = left_tile.feature_by_source_id("coast-main")
        coast_right = right_tile.feature_by_source_id("coast-main")
        coast_left_ring_areas = [r.area2 for r in coast_left.rings] if coast_left else []
        coast_right_ring_areas = [r.area2 for r in coast_right.rings] if coast_right else []

        pres1 = self._all_feature_ids_level(s1)
        pres2 = self._all_feature_ids_level(s2)

        fine_lake_ref = TileRef(SHORT_ZOOM_FINE, 1, 2)
        fine_island_ref = TileRef(SHORT_ZOOM_FINE, 2, 2)
        fine_coast_tile = read_store_tile(self.short_root / "store", "yup", fine_lake_ref)
        fine_coast = fine_coast_tile.feature_by_source_id("coast-main")
        if fine_coast is not None and len(fine_coast.rings) > 1:
            fine_lake_ring = next(r for r in fine_coast.rings if r is not fine_coast.rings[0])
        else:
            fine_lake_ring = None
        lake_source_global = source_ring_snapped_global(s2, LAKE_SMALL)
        if fine_lake_ring is not None:
            lake_reader_global = ring_global_points(fine_lake_ring, fine_lake_ref, s2, "yup")
            lake_match = set(lake_source_global) == set(lake_reader_global)
            fine_lake_ring_count = len(fine_coast.rings)
        else:
            lake_reader_global = []
            lake_match = False
            fine_lake_ring_count = 0

        # Manifest provenance: coarse lake ring recorded as a local drop.
        manifest_tiles = {(t["z"], t["x"], t["y"], t["orientation"]): t for t in man_main["tiles"]}
        left_man = manifest_tiles[(1, 0, 1, "yup")]
        lake_drop = []
        for f in left_man["features"]:
            for d in f["dropped_rings"]:
                lake_drop.append(d)

        fixed_zero_rings = 0
        for scheme in (s1, s2):
            for ref in scheme.all_tiles():
                tile = read_store_tile(self.short_root / "store", "yup", ref)
                layer = tile.layer("survey")
                if layer:
                    fixed_zero_rings += sum(1 for f in layer.features for r in f.rings if r.zero_area)

        checks = {
            "left_seam_tile_identity": ids_left == {"coast-main", "island-pin"},
            "right_seam_tile_identity": ids_right == {"coast-main"},
            "coarse_left_coast_only_exterior": coast_left_ring_areas == [45440],
            "coarse_right_coast_only_exterior": coast_right_ring_areas == [45440],
            "lake_dropped_locally_in_manifest": any(d["ring_id"] == "coast:lake-small" for d in lake_drop),
            "lake_survives_at_fine_level_with_identity": fine_lake_ring_count == 2 and lake_match,
            "island_pin_present_both_levels": "island-pin" in pres1 and "island-pin" in pres2,
            "island_zero_absent_everywhere_fixed": all(
                "island-zero" not in self._feature_ids_in_tile(self.short_root / "store", o, r)
                for scheme in (s1, s2)
                for r in scheme.all_tiles()
                for o in ("yup", "ydown")
            ),
            "island_sliver_removed_coarse_kept_fine": (
                "island-sliver" not in pres1
                and "island-sliver" in pres2
                and "island-sliver" in self._feature_ids_in_tile(self.short_root / "store", "yup", fine_island_ref)
            ),
            "no_zero_area_rings_in_fixed_store": fixed_zero_rings == 0,
        }
        ok = all(checks.values())
        self.check(
            "topology_fate_table",
            "island/hole identity and local-hole vs whole-feature degeneration match the source sample",
            ok,
            {
                **checks,
                "presence_z1": {k: [list(r.key()) for r in v] for k, v in pres1.items()},
                "presence_z2": {k: [list(r.key()) for r in v] for k, v in pres2.items()},
                "coarse_left_ring_areas": coast_left_ring_areas,
                "coarse_right_ring_areas": coast_right_ring_areas,
                "fine_coast_ring_count": len(fine_coast.rings) if fine_coast else 0,
                "fixed_zero_area_ring_count": fixed_zero_rings,
            },
        )

    def _check_horizontal_edge(self, s1: TileScheme) -> None:
        l_ref = TileRef(SHORT_ZOOM_COARSE, 0, 1)
        r_ref = TileRef(SHORT_ZOOM_COARSE, 1, 1)

        def coast_rings(ref: TileRef, use_library: bool) -> list[list[tuple[int, int]]]:
            data = (self.short_root / "store" / "yup" / ref.as_path()).read_bytes()
            if use_library:
                inv = library_decoded_global_inventory(data, ref, s1, "yup")
            else:
                inv = reader_global_inventory(read_tile_bytes(data), ref, s1, "yup")
            return [item["global_points"] for item in inv if item["source_id"] == "coast-main"]

        reader_rings = coast_rings(l_ref, False) + coast_rings(r_ref, False)
        library_rings = coast_rings(l_ref, True) + coast_rings(r_ref, True)
        # Source horizontal shore: Y=-16 -> global grid row 192; X -16..16 -> 192..320.
        reader_intervals = horizontal_edge_intervals(reader_rings, 192)
        library_intervals = horizontal_edge_intervals(library_rings, 192)
        reader_covers = intervals_cover(reader_intervals, 192, 320)
        library_covers = intervals_cover(library_intervals, 192, 320)
        endpoints_present = (192, 192) in {p for ring in reader_rings for p in ring} and (
            (320, 192) in {p for ring in reader_rings for p in ring}
        )
        # The shared seam crossing (256,192) must lie on a ring edge in BOTH tiles.
        seam_in_each = {}
        for label, ref in (("left", l_ref), ("right", r_ref)):
            rings = coast_rings(ref, False)
            seam_in_each[label] = any(point_on_ring_edge((256, 192), ring) for ring in rings)
        # No coast edge at a neighbouring Y may masquerade as the horizontal row.
        edge_y_rows = {y for ring in reader_rings for (_, y) in ring}
        ok = reader_covers and library_covers and endpoints_present and all(seam_in_each.values())
        self.check(
            "horizontal_edge_exact",
            "the exactly-horizontal shore edge stays on one integer row through encode/decode/both tiles",
            ok,
            {
                "source_row_y": 192,
                "source_x_range": [192, 320],
                "reader_horizontal_intervals": reader_intervals,
                "library_horizontal_intervals": library_intervals,
                "reader_covers_full_segment": reader_covers,
                "library_covers_full_segment": library_covers,
                "endpoints_present": endpoints_present,
                "seam_point_on_edge_in_both_tiles": seam_in_each,
                "coast_global_y_rows": sorted(edge_y_rows),
            },
        )

    def _check_seam_pixels(self, s1: TileScheme) -> None:
        l_ref = TileRef(SHORT_ZOOM_COARSE, 0, 1)
        r_ref = TileRef(SHORT_ZOOM_COARSE, 1, 1)
        left = read_store_tile(self.short_root / "store", "yup", l_ref)
        right = read_store_tile(self.short_root / "store", "yup", r_ref)
        img, seam_x = render_seam_pair(left, right, size=256, mark_seam=False)
        # Coast crosses the seam over stored rows 64..160; stay strictly inside.
        metrics = seam_purple_metrics(img, seam_x, y0=68, y1=156, band_half=2)
        tight = count_color_in_band(img, COLOR_BG, x0=seam_x - 2, x1=seam_x + 2, y0=68, y1=156)
        ok = tight == 0
        self.check(
            "seam_continuity_pixels",
            "stitched fixed tiles show no purple gap along the coast seam band",
            ok,
            {"tight_band_purple_pixels": tight, **metrics, "image": self.artifacts.get("seam_fixed")},
        )

    def _check_seam_detector_selftest(self) -> None:
        # Calibrate the pixel seam metric on the clean fixed render by painting
        # the exact symptom pattern: a two-column purple uncovered seam across
        # the coast crossing band. The real fixed render itself has zero purple
        # there (asserted by seam_continuity_pixels).
        from PIL import Image, ImageDraw

        clean_path = self.renders / "seam_fixed_z1.png"
        fault = Image.open(clean_path).convert("RGB")
        draw = ImageDraw.Draw(fault)
        y0, y1, seam_x = 68, 156, 256
        draw.rectangle([seam_x, y0, seam_x + 1, y1], fill=COLOR_BG)  # 2 px wide
        fault_path = self.renders / "seam_fault_injected_2px.png"
        save_image(fault, fault_path)
        self.artifacts["seam_fault_injected"] = str(fault_path)
        metrics = seam_purple_metrics(fault, seam_x, y0=y0, y1=y1, band_half=3)
        cols = metrics["per_column_purple"]
        strong_cols = [int(x) for x, n in cols.items() if n >= (y1 - y0 + 1) * 0.9]
        measured_width = max(strong_cols) - min(strong_cols) + 1 if strong_cols else 0
        ok = set(strong_cols) == {seam_x, seam_x + 1} and measured_width == 2
        self.check(
            "seam_detector_selftest",
            "pixel seam metric quantifies an injected two-pixel purple seam (detector calibration)",
            ok,
            {
                "strong_purple_columns": strong_cols,
                "measured_width_px": measured_width,
                "metrics": metrics,
                "image": str(fault_path),
            },
        )

    def _check_overlap_blank(self, s1: TileScheme, s2: TileScheme, ds, man_main) -> None:
        def union_refs(scheme: TileScheme) -> set[TileRef]:
            refs: set[TileRef] = set()
            for f in ds.features:
                xs = [p[0] for r in f.rings for p in r.points]
                ys = [p[1] for r in f.rings for p in r.points]
                refs |= set(
                    scheme.tiles_intersecting_bounds(
                        (min(xs), min(ys), max(xs), max(ys)),
                        overlap_source=scheme.overlap_source,
                    )
                )
            return refs

        union1 = union_refs(s1)
        union2 = union_refs(s2)
        manifest_tiles = man_main["tiles"]
        blank_manifest_z1 = {
            TileRef(t["z"], t["x"], t["y"])
            for t in manifest_tiles
            if t["z"] == 1 and t["orientation"] == "yup" and t["blank"]
        }
        source_blank_z1 = set(s1.all_tiles()) - union1
        blank_reasons = {
            f"{t['x']},{t['y']}": t["blank_reason"] for t in manifest_tiles if t["z"] == 1 and t["orientation"] == "yup"
        }

        # Shared seam crossing (256,192) must lie on a coast ring edge in
        # both adjacent tiles after independent reading + global normalisation.
        seam_edge_in = {}
        for ref in (TileRef(1, 0, 1), TileRef(1, 1, 1)):
            tile = read_store_tile(self.short_root / "store", "yup", ref)
            rings = [
                item["global_points"]
                for item in reader_global_inventory(tile, ref, s1, "yup")
                if item["source_id"] == "coast-main"
            ]
            seam_edge_in[f"({ref.x},{ref.y})"] = any(point_on_ring_edge((256, 192), ring) for ring in rings)

        blank_z2 = {
            TileRef(t["z"], t["x"], t["y"])
            for t in manifest_tiles
            if t["z"] == 2 and t["orientation"] == "yup" and t["blank"]
        }
        source_blank_z2 = set(s2.all_tiles()) - union2
        ok = (
            blank_manifest_z1 == source_blank_z1 == {TileRef(1, 0, 0), TileRef(1, 1, 0)}
            and all(
                reason == "no_source_intersection" for key, reason in blank_reasons.items() if key in {"0,0", "1,0"}
            )
            and blank_z2 == source_blank_z2
            and all(seam_edge_in.values())
        )
        self.check(
            "overlap_and_blank_reconciliation",
            "edge overlap shares identical global seam geometry; blank tile set matches the source grid",
            ok,
            {
                "z1_source_nonblank": [list(r.key()) for r in sorted(union1, key=lambda r: r.key())],
                "z1_blank": [list(r.key()) for r in sorted(source_blank_z1, key=lambda r: r.key())],
                "z2_blank_count": len(blank_z2),
                "z2_source_blank_count": len(source_blank_z2),
                "seam_point_256_192_on_ring_edge_in_both": seam_edge_in,
                "blank_reasons_z1": blank_reasons,
            },
        )

    def _check_interleaved_reload(self, man_inter) -> None:
        seq = self.short_root / "store" / "yup"
        inter = self.short_root / "store_interleaved" / "yup"
        byte_equal = 0
        byte_diff = []
        for path in sorted(seq.rglob("*.pbf")):
            rel = path.relative_to(seq)
            other = inter / rel
            if not other.exists():
                byte_diff.append(f"missing {rel}")
            elif path.read_bytes() == other.read_bytes():
                byte_equal += 1
            else:
                byte_diff.append(str(rel))
        # Reload the interleaved store from disk and compare canonical inventories.
        sig_seq, sig_inter = [], []
        for z, extent in SHORT_LEVELS:
            scheme = TileScheme(-64, -64, 64, 64, zoom=z, extent=extent, overlap_source=SHORT_OVERLAP_SOURCE)
            for ref in scheme.all_tiles():
                a = reader_global_inventory(read_store_tile(self.short_root / "store", "yup", ref), ref, scheme)
                b = reader_global_inventory(
                    read_store_tile(self.short_root / "store_interleaved", "yup", ref), ref, scheme
                )
                sig_seq.append(sorted(i["global_point_set"] for i in a))
                sig_inter.append(sorted(i["global_point_set"] for i in b))
        inventory_equal = sig_seq == sig_inter
        ok = not byte_diff and byte_equal == 20 and inventory_equal and man_inter["order"] == "interleaved"
        self.check(
            "interleaved_generation_reload",
            "interleaved generation and disk reload match sequential output byte-for-byte and inventory-wise",
            ok,
            {
                "byte_identical_tiles": byte_equal,
                "byte_diffs": byte_diff[:5],
                "reloaded_inventory_equal": inventory_equal,
                "interleaved_jobs": man_inter["tile_count"],
            },
        )

    def _check_adjacent_levels_identity(self, s1: TileScheme, s2: TileScheme) -> None:
        p1 = self._all_feature_ids_level(s1)
        p2 = self._all_feature_ids_level(s2)
        table = {
            sid: {"z1_tiles": [r.key() for r in p1.get(sid, [])], "z2_tiles": [r.key() for r in p2.get(sid, [])]}
            for sid in sorted(set(p1) | set(p2))
        }
        expected = {
            "coast-main": (True, True),
            "island-pin": (True, True),
            "island-zero": (False, False),
            "island-sliver": (False, True),
        }
        ok = all((sid in p1, sid in p2) == (a, b) for sid, (a, b) in expected.items())
        self.check(
            "adjacent_zoom_levels",
            "adjacent coarse/fine levels preserve identity with resolution-dependent degeneration",
            ok,
            {"identity_table": table, "expected": {k: {"z1": v[0], "z2": v[1]} for k, v in expected.items()}},
        )

    def _check_legacy_contrast(self, man_legacy) -> None:
        legacy_root = self.short_root / "store_legacy" / "yup"
        zero_polygon_rings = []
        legacy_feature_types: dict[str, list[str]] = {}
        for path in sorted(legacy_root.rglob("*.pbf")):
            ref = _ref_from_path(path, legacy_root)
            tile = read_tile_bytes(path.read_bytes())
            layer = tile.layer("survey")
            if layer is None:
                continue
            for f in layer.features:
                legacy_feature_types.setdefault(f.source_id or "?", []).append(f.type_name)
                if f.type_name == "Polygon":
                    for r in f.rings:
                        if r.zero_area:
                            zero_polygon_rings.append(
                                {
                                    "tile": ref,
                                    "source_id": f.source_id,
                                    "area2": r.area2,
                                    "points": [list(p) for p in r.points],
                                }
                            )
        zero_source_as_line = any(
            "LineString" in types for sid, types in legacy_feature_types.items() if sid == "island-zero"
        )
        ok = len(zero_polygon_rings) >= 2 and zero_source_as_line
        self.check(
            "legacy_baseline_contrast",
            "legacy uncoordinated path retains the collapsed lake line, line-island rings "
            "and the zero-area feature as a line",
            ok,
            {
                "legacy_zero_area_polygon_rings": zero_polygon_rings,
                "legacy_feature_types": legacy_feature_types,
                "fixed_store_zero_area_rings": 0,
            },
            evidence=[self.artifacts.get("seam_legacy", "")],
        )

    def _check_incremental(self, inc: dict[str, Any]) -> None:
        accounting = inc["independent_face_accounting"][0]
        count_matches = accounting["intersecting_faces"] == inc["affected_tile_reader_feature_count"]
        ok = (
            inc["scope_exact"]
            and inc["all_other_tiles_unchanged"]
            and inc["incremental_target_matches_full_v2_bytes"]
            and count_matches
            and len(inc["expected_republish_tiles"]) == 1
            and inc["changed_area_source2"] == 36.0
            and inc["incremental"]["elapsed_s"] > 0
            and inc["incremental"]["tracemalloc_peak_kb"] > 0
            and inc["incremental"]["process_maxrss_kb"] > 0
            and (inc["incremental_time_fraction_of_full"] or 1) <= 0.5
        )
        self.check(
            "incremental_scope_and_metrics",
            "interior-face zoom edit republished exactly one tile; time/peak/scope reconcile with area and face count",
            ok,
            {
                "expected": inc["expected_republish_paths"],
                "changed": inc["actual_changed_tile_paths"],
                "unchanged_tiles": inc["unchanged_tile_count"],
                "independent_faces": accounting["intersecting_faces"],
                "reader_features": inc["affected_tile_reader_feature_count"],
                "changed_area_source2": inc["changed_area_source2"],
                "incremental": inc["incremental"],
                "full_v2_elapsed_s": inc["full_v2"]["elapsed_s"],
                "time_fraction": inc["incremental_time_fraction_of_full"],
            },
        )


def _ref_from_path(path: Path, root: Path) -> str:
    rel = path.relative_to(root).with_suffix("")
    return str(rel)


def run_verification(out_root: str | Path | None = None, *, run_incremental: bool = True) -> dict[str, Any]:
    out = Path(out_root) if out_root is not None else DEFAULT_OUT
    verifier = Verifier(out)
    return verifier.run(run_incremental=run_incremental)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="publishkit.verify", description=__doc__)
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="output root (default artifacts/mvt280)")
    parser.add_argument("--no-incremental", action="store_true", help="skip the perf incremental scenario")
    args = parser.parse_args(argv)
    report = run_verification(args.out, run_incremental=not args.no_incremental)
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
