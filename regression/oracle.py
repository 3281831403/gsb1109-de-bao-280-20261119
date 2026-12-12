"""Independent contract oracle for MVT absolute grid coordinates.

This module expresses the coordinate contract that the released encoder is
expected to satisfy, derived from the MVT specification plus the library's
documented ``y_coord_down`` / ``extents`` / ``quantize_bounds`` semantics.

It is intentionally a *separate implementation* of the mapping (no imports from
``mapbox_vector_tile.geom_encoder``), and the canonical half-grid tables below
are pinned with hand arithmetic so that a shared misunderstanding between the
reader and this oracle cannot silently validate the product.

Convention (see mapbox_vector_tile/geom_encoder.py:``coords_on_grid`` and the
README option docs):

* Float coordinates are snapped with Python's ``round`` -- round-half-to-even
  on the binary float value (e.g. ``round(2.5) == 2``, ``round(3.5) == 4``).
* ``y_coord_down=False`` (default): the INPUT y axis is Y-up/Cartesian in the
  tile grid frame.  The wire is MVT screen coordinates (Y-down, origin
  top-left): ``wire_y = extent - snapped_y``.
* ``y_coord_down=True``: the input is already Y-down tile-local coordinates;
  ``wire_y = snapped_y`` with no reflection.
* ``quantize_bounds=(minx, miny, maxx, maxy)`` first scales world coordinates
  into ``[0, extent]`` with Y-up mapping
  ``gy = extent * (y - miny) / (maxy - miny)`` (and likewise x), rounding the
  scaled value, after which the axis rule above applies.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from regression.mvt_wire import CMD_LINE_TO, CMD_MOVE_TO, zigzag_encode

Point = Tuple[int, int]


# ---------------------------------------------------------------------------
# Canonical real samples.  Each value is an actual Python float literal (the
# exact binary half values are exact; the eps neighbours sit on either side of
# the half-cell boundary by a genuine one-rounding-error-scale offset).
# ---------------------------------------------------------------------------

# Exact half-grid probes and their hand-computed round-half-to-even snap.
# (value, snapped_with_python_round)
HALF_EVEN_TABLE: Tuple[Tuple[float, int], ...] = (
    (0.5, 0),
    (1.5, 2),
    (2.5, 2),
    (3.5, 4),
    (4.5, 4),
    (5.5, 6),
    (6.5, 6),
    (7.5, 8),
    (-0.5, 0),
    (-1.5, -2),
    (-2.5, -2),
)

# Real samples straddling a half-cell by ~1e-9 (far below one grid unit, far
# above float64 rounding noise at these magnitudes).
HALF_EPS_TABLE: Tuple[Tuple[float, int], ...] = (
    (0.5 - 1e-9, 0),
    (0.5 + 1e-9, 1),
    (1.5 - 1e-9, 1),
    (1.5 + 1e-9, 2),
    (2.5 - 1e-9, 2),
    (2.5 + 1e-9, 3),
    (3.5 - 1e-9, 3),
    (3.5 + 1e-9, 4),
    (7.5 - 1e-9, 7),
    (7.5 + 1e-9, 8),
)

# The historical *reversed/legacy* interpretation that the old self-roundtrip
# report effectively could not see: round-half-up (floor(v + 0.5)) with no
# axis reflection.  Seven exact-half probes -> 7 distinct grades 1..7;
# eight -> 8 distinct grades 1..8.  These numbers are the brief's "七档/八档".
LEGACY_HALF_UP_SEVEN: Tuple[float, ...] = tuple(k + 0.5 for k in range(7))   # 0.5 .. 6.5
LEGACY_HALF_UP_EIGHT: Tuple[float, ...] = tuple(k + 0.5 for k in range(8))   # 0.5 .. 7.5


def snap_half_even(value: float) -> int:
    """Independent re-statement of the release's ``int(round(value))`` rule."""
    return int(round(float(value)))


def snap_half_up(value: float) -> int:
    """Legacy reversed model: round half away-from-zero/up for positive values."""
    return int(math.floor(float(value) + 0.5))


@dataclass(frozen=True)
class Contract:
    """Declared encoding contract for one layer."""

    name: str
    extent: int = 4096
    y_coord_down: bool = False
    quantize_bounds: Optional[Tuple[float, float, float, float]] = None

    def snap_input(self, x: float, y: float) -> Point:
        """Apply quantize_bounds scaling (if any) and half-even snapping.

        Operation order mirrors ``encoder.quantize`` (scale factor computed
        first, then multiplied) so that real near-half samples resolve the same
        way down to the last float ULP.
        """
        if self.quantize_bounds is not None:
            minx, miny, maxx, maxy = self.quantize_bounds
            xfac = self.extent / (maxx - minx)
            yfac = self.extent / (maxy - miny)
            x = xfac * (float(x) - minx)
            y = yfac * (float(y) - miny)
        return snap_half_even(x), snap_half_even(y)

    def to_wire(self, x: float, y: float) -> Point:
        """Map an input coordinate all the way to the absolute wire grid."""
        rx, ry = self.snap_input(x, y)
        wy = ry if self.y_coord_down else self.extent - ry
        return rx, wy

    def inverse_wire_to_input_frame(self, wire_point: Point) -> Point:
        """What the product decoder should return for this contract."""
        wx, wy = wire_point
        if self.y_coord_down:
            return wx, wy
        return wx, self.extent - wy


# ---------------------------------------------------------------------------
# Exact command-stream golden builders (independent of geom_encoder)
# ---------------------------------------------------------------------------

def point_command_words(wire_point: Point) -> List[int]:
    x, y = wire_point
    return [(1 << 3) | CMD_MOVE_TO, zigzag_encode(x), zigzag_encode(y)]


def line_command_words(wire_points: Sequence[Point]) -> List[int]:
    """Build the command words the release encoder emits for a retained line.

    The first point is a MoveTo(1) encoded as a delta from (0,0); the remaining
    distinct points become one LineTo with one pair each.  Callers must pass
    adjacent points that survive snapping to distinct cells (zero-delta pairs
    are skipped by the encoder and are covered by the degeneracy cases).
    """
    if not wire_points:
        raise ValueError("line needs at least one point")
    words = point_command_words(wire_points[0])
    deltas: List[Point] = []
    prev = wire_points[0]
    for point in wire_points[1:]:
        if point == prev:
            # The release encoder drops zero-delta followers; a golden for a
            # retained line therefore must not contain them.
            raise ValueError(f"zero-delta step at {point}; use a degeneracy fixture")
        deltas.append((point[0] - prev[0], point[1] - prev[1]))
        prev = point
    if deltas:
        words.append((len(deltas) << 3) | CMD_LINE_TO)
        for dx, dy in deltas:
            words.append(zigzag_encode(dx))
            words.append(zigzag_encode(dy))
    return words


def multipoint_command_words(wire_points: Sequence[Point]) -> List[int]:
    """One MoveTo with length N (the encoder's MultiPoint shape)."""
    words = [(len(wire_points) << 3) | CMD_MOVE_TO]
    px = py = 0
    for x, y in wire_points:
        words.append(zigzag_encode(x - px))
        words.append(zigzag_encode(y - py))
        px, py = x, y
    return words


# ---------------------------------------------------------------------------
# Mismatch triage
# ---------------------------------------------------------------------------

def point_table_divergence(
    actual: Sequence[Point], expected: Sequence[Point]
) -> Optional[Dict[str, Any]]:
    """Return the first mismatching position between two absolute tables."""
    for index, (got, want) in enumerate(zip(actual, expected)):
        if got != want:
            return {"index": index, "actual": got, "expected": want}
    if len(actual) != len(expected):
        return {"index": min(len(actual), len(expected)), "actual_len": len(actual), "expected_len": len(expected)}
    return None


def classify_coordinate_failure(
    *,
    declared: Contract,
    actual_wire: Sequence[Point],
    declared_golden: Sequence[Point],
    extent_metadata: Optional[int] = None,
) -> Tuple[str, str, Dict[str, Any]]:
    """Decide ARTIFACT_COORD vs CONFIG_ATTRIBUTION for a coordinate mismatch.

    Returns ``(klass, hint, evidence)``.  If the observed bytes match an
    alternate but self-consistent convention (opposite Y axis, or the layer's
    own extent metadata disagrees with the declared one), the problem is
    attributed to configuration ownership; otherwise the artifact is wrong.
    """
    divergence = point_table_divergence(actual_wire, declared_golden)
    evidence: Dict[str, Any] = {"first_divergence": divergence}

    # The layer's own extent field is part of the artifact and must equal the
    # contract extent.  A mismatch here is a configuration-attribution symptom:
    # the option that produced the layer is not the one the case declared.
    if extent_metadata is not None and extent_metadata != declared.extent:
        evidence["declared_extent"] = declared.extent
        evidence["wire_layer_extent"] = extent_metadata
        return (
            "CONFIG_ATTRIBUTION",
            f"layer extent on the wire is {extent_metadata} but the case declared "
            f"{declared.extent}; the per-layer option attached to this layer is wrong or leaked.",
            evidence,
        )

    # Does the observed table equal the golden for the opposite axis convention
    # at the same extent?  declared_golden is already in WIRE coordinates for
    # the declared contract; flipping the declared input axis maps every wire
    # y to E - wy (x unchanged).  A match means the bytes are a valid tile for
    # the other y_coord_down setting -> attribution, not corrupt coordinates.
    alternate_axis_table = [(x, declared.extent - wy) for (x, wy) in declared_golden]
    if list(actual_wire) == alternate_axis_table and alternate_axis_table != list(declared_golden):
        evidence["matches_alternate"] = "opposite y_coord_down interpretation"
        return (
            "CONFIG_ATTRIBUTION",
            "wire coordinates match the contract with the Y axis flipped "
            "(the layer was encoded under the opposite y_coord_down setting).",
            evidence,
        )

    # Does the observed table match a different extent entirely?  Search a small
    # set of plausible extents (7/8/256/512/1024/2048/4096/8192).
    for candidate_e in (7, 8, 16, 32, 50, 128, 256, 512, 1024, 2048, 4096, 8192):
        if candidate_e == declared.extent:
            continue
        # Rebuild the declared *input snap* table and re-map with candidate E.
        # declared_golden is wire for declared E; recover snapped input ry.
        if declared.y_coord_down:
            snapped = list(declared_golden)
        else:
            snapped = [(x, declared.extent - wy) for (x, wy) in declared_golden]
        remapped = [(x, candidate_e - ry) for (x, ry) in snapped]
        if list(actual_wire) == remapped:
            evidence["matches_alternate"] = f"extent={candidate_e} default y-up mapping"
            return (
                "CONFIG_ATTRIBUTION",
                f"wire coordinates match an encoding with extents={candidate_e} "
                f"instead of declared extents={declared.extent}.",
                evidence,
            )

    return (
        "ARTIFACT_COORD",
        "independent protobuf read shows absolute grid points that match neither "
        "the declared contract nor any plausible per-layer convention.",
        evidence,
    )
