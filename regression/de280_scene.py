"""DE-280 canonical publish-scene contract for the independent regression.

This module encodes the compact acceptance scene from the DE-280 task family as
self-contained data and checks the properties the brief calls out, using only
the real released encoder plus :mod:`regression.mvt_wire`:

* the same physical tile reached through the two legitimate Y entries
  (planner maps source -> tile-local Y-up integer grid and the library default
  encoder performs the single ``E - y`` reflection, OR the planner pre-reflects
  to Y-down input and the library runs with ``y_coord_down=True``) must yield
  byte-identical wire coordinates -- the two entries must not reflect twice;
* a mis-attributed second entry (pre-reflected geometry fed to the default
  Y-up encoder) is exactly the double-reflection fault and the triage classifier
  must name it ``CONFIG_ATTRIBUTION`` rather than a random artifact error;
* seam vertices shared by two neighbouring tiles round to the same global
  integer grid coordinate at both the coarse (z=1, extent 256, K=4) and fine
  (z=2, extent 1024, K=32) levels;
* the canonical degeneration ledger (narrow lake, collinear zero-area island,
  thin sliver, pin island) has the pinned integer-area classification at each
  level -- half-grid source coordinates make the coarse/fine difference exact.

The tile-pyramid math here is an independent re-implementation of the published
contract; it does not import any external ``publishkit`` package.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Sequence, Tuple

from regression import mvt_wire as wire
from regression.oracle import Contract, classify_coordinate_failure
from regression.report import CaseResult, Class

Point = Tuple[int, int]

# --- Canonical DE-280 short-seam acceptance scene (source plane, Y-up) ------

DE280_BOUNDS: Tuple[float, float, float, float] = (-64.0, -64.0, 64.0, 64.0)

COARSE_LEVEL: Tuple[int, int] = (1, 256)   # z=1, 2x2 tiles, 4 grid units/source
FINE_LEVEL: Tuple[int, int] = (2, 1024)    # z=2, 4x4 tiles, 32 grid units/source

COAST_OUTER: Tuple[Tuple[float, float], ...] = (
    (-48.0, -40.0), (48.0, -40.0), (48.0, -8.0), (16.0, -8.0),
    (16.0, -16.0), (-16.0, -16.0), (-16.0, -8.0), (-48.0, -8.0),
)
LAKE_SMALL: Tuple[Tuple[float, float], ...] = (
    (-3.05, -19.5), (-2.95, -19.5), (-2.95, -17.5), (-3.05, -17.5),
)
ISLAND_PIN: Tuple[Tuple[float, float], ...] = (
    (-4.0, -13.5), (-2.0, -13.5), (-2.0, -11.5), (-4.0, -11.5),
)
ISLAND_ZERO: Tuple[Tuple[float, float], ...] = (
    (8.0, -34.0), (20.0, -34.0), (20.0, -34.0), (8.0, -34.0),
)
ISLAND_SLIVER: Tuple[Tuple[float, float], ...] = (
    (8.0, -24.0), (20.0, -24.0), (20.0, -23.9), (8.0, -23.9),
)

SCENE_RINGS: Dict[str, Tuple[Tuple[float, float], ...]] = {
    "coast-main:outer": COAST_OUTER,
    "coast-main:lake-small": LAKE_SMALL,
    "island-pin:outer": ISLAND_PIN,
    "island-zero:line": ISLAND_ZERO,
    "island-sliver:outer": ISLAND_SLIVER,
}

LAYER_NAME = "de280_survey"


def half_up(value: float) -> int:
    """The publish planner's deterministic half-up global grid snap."""
    return int(math.floor(float(value) + 0.5))


def ring_area2(points: Sequence[Point]) -> int:
    total = 0
    n = len(points)
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        total += x1 * y2 - x2 * y1
    return total


@dataclass(frozen=True)
class Pyramid:
    zoom: int
    extent: int
    bounds: Tuple[float, float, float, float] = DE280_BOUNDS

    @property
    def n(self) -> int:
        return 1 << self.zoom

    @property
    def scale(self) -> float:
        minx, miny, maxx, maxy = self.bounds
        return self.n * self.extent / (maxx - minx)

    def to_global_yup(self, x: float, y: float) -> Point:
        minx, miny, _, _ = self.bounds
        k = self.scale
        return (half_up((x - minx) * k), half_up((y - miny) * k))

    def source_to_local_yup(self, x: float, y: float, rx: int, ry_slippy: int) -> Point:
        """Source Y-up point -> snapped tile-local Y-up integer (u, v)."""
        gx, gy_up = self.to_global_yup(x, y)
        y_up_row = self.n - 1 - ry_slippy
        return gx - rx * self.extent, gy_up - y_up_row * self.extent

    def global_screen(self, rx: int, ry_slippy: int, wire_point: Point) -> Point:
        """Reconstruct shared global MVT screen coordinates from a tile wire point."""
        wx, wy = wire_point
        return rx * self.extent + wx, ry_slippy * self.extent + wy


def snapped_global_ring(pyramid: Pyramid, ring: Sequence[Tuple[float, float]]) -> List[Point]:
    return [pyramid.to_global_yup(x, y) for x, y in ring]


def degeneration_ledger() -> Dict[str, Dict[str, Any]]:
    """Pinned integer-area classification of every canonical ring at both levels."""
    ledger: Dict[str, Dict[str, Any]] = {}
    for level_name, (z, e) in (("coarse_z1_e256", COARSE_LEVEL), ("fine_z2_e1024", FINE_LEVEL)):
        pyramid = Pyramid(z, e)
        for ring_id, ring in SCENE_RINGS.items():
            snapped = snapped_global_ring(pyramid, ring)
            area2 = ring_area2(snapped)
            distinct = len(set(snapped))
            ledger[f"{level_name}:{ring_id}"] = {
                "snapped_global": snapped,
                "area2": area2,
                "distinct_points": distinct,
                "zero_area": area2 == 0,
            }
    return ledger


# Pinned ledger expectations (hand arithmetic over the canonical coordinates).
PINNED_LEDGER: Dict[str, Dict[str, Any]] = {
    # Coarse K=4: the 0.1-wide lake spans 0.4 global units -> both X snaps agree.
    "coarse_z1_e256:coast-main:lake-small": {"area2": 0, "zero_area": True},
    # The source-zero collinear ring stays zero at every level.
    "coarse_z1_e256:island-zero:line": {"area2": 0, "zero_area": True},
    "fine_z2_e1024:island-zero:line": {"area2": 0, "zero_area": True},
    # The 12 x 0.1 sliver is 12 x 0.4 global at coarse -> Y collapses.
    "coarse_z1_e256:island-sliver:outer": {"area2": 0, "zero_area": True},
    # At fine K=32 the sliver is 384 x 3 global -> real area.
    "fine_z2_e1024:island-sliver:outer": {"area2": 2304, "zero_area": False},
    # The lake is a real 4 x 64 rectangle at fine.
    "fine_z2_e1024:coast-main:lake-small": {"area2": 512, "zero_area": False},
    # Pin island is an 8 x 8 coarse square and 64 x 64 fine square.
    "coarse_z1_e256:island-pin:outer": {"area2": 128, "zero_area": False},
    "fine_z2_e1024:island-pin:outer": {"area2": 8192, "zero_area": False},
}


def _encode_polygon_tile(product: Dict[str, Any], ring_local: Sequence[Point], extent: int, y_down: bool, fid: int) -> bytes:
    ring = [list(p) for p in ring_local]
    if ring[0] != ring[-1]:
        ring.append(list(ring[0]))
    feature = {
        "id": fid,
        "geometry": {"type": "Polygon", "coordinates": [ring]},
        "properties": {"source_id": "de280-cross-entry"},
    }
    options = {"extents": extent, "y_coord_down": y_down, "check_winding_order": False}
    return product["encode"](
        {"name": LAYER_NAME, "features": [feature]},
        per_layer_options={LAYER_NAME: options},
        default_options=None,
    )


def run_de280_publish_contract() -> CaseResult:
    result = CaseResult(
        "de280-publish-cross-entry-seam",
        "DE-280 scene: dual Y entries converge, seam grid shared, degeneration ledger pinned",
        "de280-publish",
    )
    start = time.perf_counter()
    try:
        from regression import engine

        product = engine.load_product()
    except Exception as exc:  # pragma: no cover
        result.status = "ERROR"
        result.fail("product-import", Class.ENVIRONMENT, str(exc))
        result.duration_ms = (time.perf_counter() - start) * 1000
        return result

    try:
        ledger = degeneration_ledger()
        result.observations["ledger"] = {k: {"area2": v["area2"], "zero_area": v["zero_area"]} for k, v in ledger.items()}

        # --- Ledger pinning -------------------------------------------------
        for key, pinned in PINNED_LEDGER.items():
            actual = ledger[key]
            for field_name, expected in pinned.items():
                if actual[field_name] != expected:
                    result.fail(
                        f"degeneration-ledger:{key}:{field_name}",
                        Class.HARNESS_READER,
                        f"canonical ledger {key} {field_name}={actual[field_name]!r} != pinned {expected!r}",
                        expected=expected, actual=actual[field_name],
                        evidence={"snapped_global": actual["snapped_global"]},
                    )
        result.info("degeneration-ledger",
                    "coarse lake/zero-island/sliver collapse to zero area; fine lake/sliver/pin are real; "
                    "source-zero island stays zero at both levels")

        # --- Cross-entry axis convergence on the coast ring (coarse E=256) -
        pyramid_c = Pyramid(*COARSE_LEVEL)
        # Full coast ring snapped in the coarse global grid, used as tile-local
        # Y-up integers in the left bottom tile frame (origin global (0,0)).
        local_yup = snapped_global_ring(pyramid_c, COAST_OUTER)
        correct_stored = [(u, COARSE_LEVEL[1] - v) for u, v in local_yup]
        pre_reflected_ydown = list(correct_stored)  # publisher entry already mapped to stored Y-down

        bytes_yup_path = _encode_polygon_tile(product, local_yup, 256, y_down=False, fid=7001)
        bytes_ydown_path = _encode_polygon_tile(product, pre_reflected_ydown, 256, y_down=True, fid=7001)

        tile_yup = wire.parse_tile(bytes_yup_path)
        tile_ydown = wire.parse_tile(bytes_ydown_path)
        f_yup = tile_yup.layer(LAYER_NAME).features[0]
        f_ydown = tile_ydown.layer(LAYER_NAME).features[0]

        if f_yup.geometry.vertices != correct_stored:
            klass, hint, evidence = classify_coordinate_failure(
                declared=Contract(LAYER_NAME, 256, False),
                actual_wire=f_yup.geometry.vertices,
                declared_golden=correct_stored,
                extent_metadata=256,
            )
            result.fail("cross-entry:yup-path-grid", klass,
                        "library Y-up entry did not write the pinned stored grid",
                        expected=correct_stored, actual=f_yup.geometry.vertices, evidence=evidence, hint=hint)
        if f_ydown.geometry.vertices != correct_stored:
            result.fail("cross-entry:ydown-path-grid", Class.ARTIFACT_COORD,
                        "pre-reflected Y-down entry with y_coord_down=True must write the same stored grid",
                        expected=correct_stored, actual=f_ydown.geometry.vertices)
        if f_yup.geometry_raw != f_ydown.geometry_raw:
            result.fail("cross-entry:byte-identical", Class.CONFIG_ATTRIBUTION,
                        "the two legitimate Y entry/config paths must serialize identical geometry bytes",
                        expected=f_yup.geometry_raw.hex(), actual=f_ydown.geometry_raw.hex())
        else:
            result.info("cross-entry-convergence",
                        "Y-up entry (encoder flips once) and pre-reflected Y-down entry (encoder no-flip) "
                        "produce byte-identical coast wire geometry")

        # --- Double-reflection mis-attribution must be triaged as config ----
        bytes_double = _encode_polygon_tile(product, pre_reflected_ydown, 256, y_down=False, fid=7002)
        tile_double = wire.parse_tile(bytes_double)
        f_double = tile_double.layer(LAYER_NAME).features[0]
        doubled_table = [(u, v) for u, v in local_yup]  # E - (E - v) == v
        if f_double.geometry.vertices != doubled_table:
            result.fail("double-reflection-contrast:shape", Class.HARNESS_READER,
                        "the mis-attributed double-flip path should reduce to the Y-up local table",
                        expected=doubled_table, actual=f_double.geometry.vertices)
        triage_klass, triage_hint, triage_evidence = classify_coordinate_failure(
            declared=Contract(LAYER_NAME, 256, False),
            actual_wire=f_double.geometry.vertices,
            declared_golden=correct_stored,
            extent_metadata=256,
        )
        if triage_klass != Class.CONFIG_ATTRIBUTION:
            result.fail("double-reflection-triage", Class.HARNESS_READER,
                        f"double-reflection mismatch should be classified CONFIG_ATTRIBUTION, got {triage_klass}",
                        expected=Class.CONFIG_ATTRIBUTION, actual=triage_klass,
                        evidence=triage_evidence, hint=triage_hint)
        else:
            result.info("double-reflection-triage",
                        "mis-attributed second Y entry detected and localised as CONFIG_ATTRIBUTION "
                        "(bytes match the opposite axis convention, not a corrupt artifact)")
        result.observations["cross_entry"] = {
            "correct_stored_y": [p[1] for p in correct_stored],
            "double_flip_y": [p[1] for p in doubled_table],
            "triage_class": triage_klass,
        }

        # --- Seam shared-grid equality across neighbouring tiles -------------
        seam_checks = []
        # Coarse z1/E256: seam X=0 between rx=0 and rx=1 in slippy row ry=1.
        pc = Pyramid(*COARSE_LEVEL)
        left_seg = [pc.source_to_local_yup(-16.0, -16.0, 0, 1), pc.source_to_local_yup(0.0, -16.0, 0, 1)]
        right_seg = [pc.source_to_local_yup(0.0, -16.0, 1, 1), pc.source_to_local_yup(16.0, -16.0, 1, 1)]
        seam_checks.append(("coarse", 1, 256, 1, 0, 1, left_seg, right_seg, (256, 320)))
        # Fine z2/E1024: seam X=0 between rx=1 and rx=2 in slippy row ry=2.
        pf = Pyramid(*FINE_LEVEL)
        left_seg_f = [pf.source_to_local_yup(-16.0, -16.0, 1, 2), pf.source_to_local_yup(0.0, -16.0, 1, 2)]
        right_seg_f = [pf.source_to_local_yup(0.0, -16.0, 2, 2), pf.source_to_local_yup(16.0, -16.0, 2, 2)]
        seam_checks.append(("fine", 2, 1024, 2, 1, 2, left_seg_f, right_seg_f, (2048, 2560)))

        seam_observations = []
        for level_name, zoom, extent, ry, left_rx, right_rx, left_local, right_local, expected_global_seam in seam_checks:
            def encode_line(local_points: Sequence[Point], fid: int) -> wire.WireTile:
                feat = {
                    "id": fid,
                    "geometry": {"type": "LineString", "coordinates": [list(p) for p in local_points]},
                    "properties": {"source_id": "seam-shore"},
                }
                data = product["encode"](
                    {"name": LAYER_NAME, "features": [feat]},
                    per_layer_options={LAYER_NAME: {"extents": extent, "y_coord_down": False,
                                                    "check_winding_order": False}},
                    default_options=None,
                )
                return wire.parse_tile(data)

            tl = encode_line(left_local, 7101)
            tr = encode_line(right_local, 7102)
            wl = tl.layer(LAYER_NAME).features[0].geometry.vertices
            wr = tr.layer(LAYER_NAME).features[0].geometry.vertices
            # Correct Y-up entry maps local Y-up v -> stored E-v.
            wl_stored = [(u, extent - v) for u, v in left_local]
            wr_stored = [(u, extent - v) for u, v in right_local]
            if wl != wl_stored or wr != wr_stored:
                result.fail(f"seam-grid:{level_name}", Class.ARTIFACT_COORD,
                            f"{level_name} seam segments did not get the pinned wire grid",
                            expected={"left": wl_stored, "right": wr_stored},
                            actual={"left": wl, "right": wr})
            left_seam_wire = wl[-1]      # endpoint at X=0
            right_seam_wire = wr[0]      # start point at X=0
            pyramid = Pyramid(zoom, extent)
            glob_left = pyramid.global_screen(left_rx, ry, left_seam_wire)
            glob_right = pyramid.global_screen(right_rx, ry, right_seam_wire)
            seam_ok = glob_left == glob_right == expected_global_seam
            seam_observations.append({
                "level": level_name, "left_local": left_local, "right_local": right_local,
                "left_wire_seam": left_seam_wire, "right_wire_seam": right_seam_wire,
                "global_seam_left": glob_left, "global_seam_right": glob_right,
                "expected_global_seam": expected_global_seam,
            })
            if not seam_ok:
                result.fail(f"seam-shared-global-grid:{level_name}", Class.ARTIFACT_COORD,
                            f"{level_name} seam vertex does not coincide in the two neighbouring tiles",
                            expected=expected_global_seam, actual={"left": glob_left, "right": glob_right})
        result.observations["seams"] = seam_observations
        result.info("seam-shared-grid",
                    "coarse seam global (256,320) and fine seam global (2048,2560) coincide across neighbours")

    except Exception as exc:  # noqa: BLE001
        result.status = "ERROR"
        import traceback

        result.fail("de280-check-execution", Class.HARNESS_READER, f"{type(exc).__name__}: {exc}",
                    evidence={"traceback": traceback.format_exc()[-1500:]})
    result.duration_ms = (time.perf_counter() - start) * 1000
    return result
