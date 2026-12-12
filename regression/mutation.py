"""Fault-injection self-checks proving the regression has teeth.

Each mutant is a small, localized corruption of the *product* behaviour that
matches one of the defect classes in the task brief (Y reflection at the encode
entry removed/doubled, half-grid rounding rule reversed, per-layer extent option
mis-attributed, collapsed short line retained instead of omitted).  The real
regression engine must flag every mutant through its classified findings.

Patches are applied with ``mock.patch`` context managers and always restored;
this module never modifies the source tree.
"""

from __future__ import annotations

import math
from contextlib import contextmanager
from typing import Any, Callable, Dict, List

from unittest import mock

from regression import cases
from regression import engine


@contextmanager
def _patch_coords(mutant: Callable[..., Any]):
    from mapbox_vector_tile.geom_encoder import GeometryEncoder

    with mock.patch.object(GeometryEncoder, "coords_on_grid", mutant):
        yield


def _coords_no_flip(self: Any, x: float, y: float):
    if isinstance(x, float):
        x = int(round(x))
    if isinstance(y, float):
        y = int(round(y))
    # Mutant: the encode-entry Y reflection is missing (axis treated as Y-down
    # while the layer contract still declares the default Y-up convention).
    return x, y


def _coords_double_flip(self: Any, x: float, y: float):
    if isinstance(x, float):
        x = int(round(x))
    if isinstance(y, float):
        y = int(round(y))
    if not self._y_coord_down:
        # Mutant: the reflection is applied twice at the grid entry, cancelling
        # itself on the wire exactly like a two-entry reflection mismatch.
        y = self._extents - y
        y = self._extents - y
    return x, y


def _coords_half_up(self: Any, x: float, y: float):
    # Mutant: round-half-up instead of Python's round-half-to-even; exact-half
    # probes move by one grid cell at the lower-even ties.
    def snap(value: Any) -> int:
        return int(math.floor(float(value) + 0.5)) if isinstance(value, float) else int(value)

    hx, hy = snap(x), snap(y)
    if not self._y_coord_down:
        hy = self._extents - hy
    return hx, hy


def _patch_retain_collapsed_line():
    """Patch GeometryEncoder.encode so a fully collapsed line is retained as a
    MoveTo-only feature (the alternative degeneracy convention the old report
    effectively assumed when it claimed the two endpoints still differed)."""
    from mapbox_vector_tile.geom_encoder import GeometryEncoder
    from mapbox_vector_tile.utils import zig_zag_encode

    original_encode = GeometryEncoder.encode

    def mutant_encode(self: Any, shape: Any):
        encoded = original_encode(self, shape)
        if not encoded and getattr(shape, "geom_type", "") == "LineString":
            coords = list(shape.coords)
            x = int(round(float(coords[0][0])))
            y = int(round(float(coords[0][1])))
            if not self._y_coord_down:
                y = self._extents - y
            self._geometry = [(1 << 3) | 1, zig_zag_encode(x), zig_zag_encode(y)]
            return self._geometry
        return encoded

    return mock.patch.object(GeometryEncoder, "encode", mutant_encode)


@contextmanager
def _patch_force_extent_4096():
    """Mutant: per-layer extents option is ignored/overwritten globally, so a
    layer configured with extent 7/8 is attributed the default 4096."""
    import mapbox_vector_tile.encoder as mvt_encoder

    real_get_options = mvt_encoder.get_encode_options

    def forced(layer_options=None, default_options=None):
        options = dict(real_get_options(layer_options=layer_options, default_options=default_options))
        options["extents"] = 4096
        return options

    with mock.patch.object(mvt_encoder, "get_encode_options", forced):
        yield


def _detection_summary(results: List[Any]) -> Dict[str, Any]:
    classes = sorted({f.klass for r in results for f in r.findings if f.severity == "FAIL"})
    checks = [
        {"case_id": r.case_id, "status": r.status,
         "fail_checks": [f.check for f in r.findings if f.severity == "FAIL"],
         "classes": sorted({f.klass for f in r.findings if f.severity == "FAIL"})}
        for r in results
    ]
    detected = any(r.status == "FAIL" for r in results)
    return {"detected": detected, "classes": classes, "runs": checks}


def run_mutation_battery() -> List[Dict[str, Any]]:
    """Run every injected mutant; return a matrix with detection verdicts."""
    battery: List[Dict[str, Any]] = []

    def record(mutant_id: str, description: str, context: Any, runners: List[Callable[[], Any]]):
        with context:
            results = [runner() for runner in runners]
        summary = _detection_summary(results)
        battery.append({"mutant": mutant_id, "description": description, **summary})

    record(
        "M1-axis-reflection-removed",
        "encoder omits the default Y-up -> MVT Y-down reflection",
        _patch_coords(_coords_no_flip),
        [lambda: engine.run_scenario(cases.twin_scenario())],
    )
    record(
        "M2-axis-reflection-doubled",
        "Y reflection applied twice at the grid entry and cancels on the wire",
        _patch_coords(_coords_double_flip),
        [lambda: engine.run_scenario(cases.twin_scenario())],
    )
    record(
        "M3-rounding-half-up",
        "half-grid ties use round-half-up, shifting sentinel points by one cell",
        _patch_coords(_coords_half_up),
        [lambda: engine.run_scenario(cases.twin_scenario()),
         lambda: engine.run_scenario(cases._half_matrix_scenario(False))],
    )
    record(
        "M4-per-layer-extent-misattribution",
        "per-layer extents=7/8 is overwritten by the global 4096",
        _patch_force_extent_4096(),
        [lambda: engine.run_scenario(cases.twin_scenario()),
         lambda: engine.run_isolation_check()],
    )
    record(
        "M5-collapsed-line-retained",
        "a rounding-collapsed short line is emitted as a retained MoveTo feature",
        _patch_retain_collapsed_line(),
        [lambda: engine.run_scenario(cases.short_line_collapsed_scenario()),
         lambda: engine.run_scenario(cases.quantized_micro_line_collapsed_scenario())],
    )
    return battery


def render_mutation_matrix(battery: List[Dict[str, Any]]) -> str:
    lines = ["MUTATION SELF-CHECK (the suite must detect every injected fault)"]
    for item in battery:
        verdict = "DETECTED " if item["detected"] else "ESCAPED  "
        lines.append(f"  [{verdict}] {item['mutant']}: {item['description']}")
        lines.append(f"               classes={item['classes']}")
        for run in item["runs"]:
            lines.append(f"               - {run['case_id']}: {run['status']} {run['fail_checks']}")
    escaped = [item["mutant"] for item in battery if not item["detected"]]
    lines.append("  " + ("ALL MUTANTS DETECTED" if not escaped else f"ESCAPED MUTANTS: {escaped}"))
    return "\n".join(lines)
