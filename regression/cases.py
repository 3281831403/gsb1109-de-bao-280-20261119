"""Declarative regression scenarios and canonical real-sample fixtures.

Each :class:`Scenario` is encoded by the *real* released ``mapbox_vector_tile``
encoder (except the hand-built wire artifact, which is assembled directly with
the independent writer) and then interpreted only through
:mod:`regression.mvt_wire`.  Expected absolute grid tables are pinned literals
where the brief's sentinel scenarios are concerned; the :mod:`regression.oracle`
formula is used for the broader sampling matrix and is itself cross-checked
against the pinned half-even table.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from regression import mvt_wire as wire
from regression.oracle import (
    Contract,
    HALF_EPS_TABLE,
    HALF_EVEN_TABLE,
    point_command_words,
)

Point = Tuple[int, int]


# ---------------------------------------------------------------------------
# Expectation model
# ---------------------------------------------------------------------------

@dataclass
class FeatureExpectation:
    feature_id: Optional[int]
    ftype: int
    vertices: List[Point]                       # expected absolute wire vertices
    input_coords: Any = None                   # original input coords (decoder witness)
    command_words: Optional[List[int]] = None  # exact decoded geometry varint words
    properties: Optional[Dict[str, Any]] = None
    select_by_marker: Optional[Tuple[str, Any]] = None


@dataclass
class LayerExpectation:
    name: str
    contract: Contract
    features: List[FeatureExpectation] = field(default_factory=list)
    feature_count: Optional[int] = None  # exact number of features allowed on the wire
    version: int = 2


@dataclass
class Scenario:
    id: str
    title: str
    group: str
    layers: List[Dict[str, Any]]
    per_layer_options: Dict[str, Dict[str, Any]]
    default_options: Optional[Dict[str, Any]]
    expected: List[LayerExpectation]
    raw_tile: Optional[bytes] = None  # when set, skip the product encoder


# ---------------------------------------------------------------------------
# Small builders
# ---------------------------------------------------------------------------

def point_feature(fid: int, x: float, y: float, **properties: Any) -> Dict[str, Any]:
    return {
        "id": fid,
        "geometry": {"type": "Point", "coordinates": [x, y]},
        "properties": properties,
    }


def line_feature(fid: int, coords: Sequence[Sequence[float]], **properties: Any) -> Dict[str, Any]:
    return {
        "id": fid,
        "geometry": {"type": "LineString", "coordinates": [list(c) for c in coords]},
        "properties": properties,
    }


def _point_expectation(
    fid: int,
    contract: Contract,
    x: float,
    y: float,
    *,
    pinned_wire: Optional[Point] = None,
    properties: Optional[Dict[str, Any]] = None,
) -> FeatureExpectation:
    expected_wire = pinned_wire if pinned_wire is not None else contract.to_wire(x, y)
    return FeatureExpectation(
        feature_id=fid,
        ftype=wire.GEOM_POINT,
        vertices=[expected_wire],
        input_coords=[x, y],
        command_words=point_command_words(expected_wire),
        properties=properties,
    )


# ---------------------------------------------------------------------------
# Scenario 1/2: half-grid + epsilon real sampling matrix, both axis conventions
# ---------------------------------------------------------------------------

def _half_matrix_scenario(y_down: bool) -> Scenario:
    config_name = "ydown" if y_down else "yup"
    layer_name = f"half_matrix_{config_name}"
    contract = Contract(name=layer_name, extent=4096, y_coord_down=y_down)
    rows: List[Tuple[str, float]] = []
    for value, _snapped in HALF_EVEN_TABLE:
        rows.append((f"half-even:{value!r}", value))
    for value, _snapped in HALF_EPS_TABLE:
        rows.append((f"half-eps:{value!r}", value))

    features: List[Dict[str, Any]] = []
    expectations: List[FeatureExpectation] = []
    fid = 2000
    for label, value in rows:
        # Same real probe value on both axes; the contract maps x as a plain
        # snap and y through the layer's axis rule, so each feature exercises
        # both the rounding boundary and the absolute Y placement.
        features.append(point_feature(fid, value, value, probe=label, kind="half-grid-sample"))
        expectations.append(
            _point_expectation(
                fid,
                contract,
                value,
                value,
                properties={"probe": label, "kind": "half-grid-sample"},
            )
        )
        fid += 1

    options = {"extents": 4096, "y_coord_down": y_down}
    return Scenario(
        id=f"half-grid-matrix-{config_name}",
        title=f"Half-grid and +/-epsilon real samples, y_coord_down={y_down}",
        group="grid-and-axis",
        layers=[{"name": layer_name, "features": features}],
        per_layer_options={layer_name: options},
        default_options=None,
        expected=[LayerExpectation(name=layer_name, contract=contract, features=expectations)],
    )


# ---------------------------------------------------------------------------
# Scenario 3: the headline twin layers over the same world half-grid strip,
# one integer range of depth 7 and one of depth 8 ("七档 / 八档").
# ---------------------------------------------------------------------------

TWIN_PROBES: Tuple[Tuple[int, float], ...] = tuple((k, k + 0.5) for k in range(8))

# Pinned absolute wire tables captured by independent arithmetic and confirmed
# against the product bytes through the standalone reader.
TWIN_GOLDEN_7: Tuple[Point, ...] = (
    (0, 7), (1, 5), (2, 5), (3, 3), (4, 3), (5, 1), (6, 1), (7, -1),
)
TWIN_GOLDEN_8: Tuple[Point, ...] = (
    (0, 8), (1, 6), (2, 6), (3, 4), (4, 4), (5, 2), (6, 2), (7, 0),
)

TWIN_REPEAT_INPUT: Point = (4.0, 2.5)
TWIN_REPEAT_COUNT = 4


def twin_layer_payload(extent: int, id_base: int, *, with_repeats: bool = False) -> Dict[str, Any]:
    name = f"twin{extent}"
    features: List[Dict[str, Any]] = []
    for k, (x, y) in enumerate(TWIN_PROBES):
        features.append(
            point_feature(id_base + k, x, y, role="twin-probe", seq=k, range_depth=extent)
        )
    if with_repeats:
        rx, ry = TWIN_REPEAT_INPUT
        for r in range(TWIN_REPEAT_COUNT):
            features.append(
                point_feature(
                    id_base + 100 + r,
                    rx,
                    ry,
                    role="repeat-measurement",
                    rep=r,
                    range_depth=extent,
                )
            )
    return {"name": name, "features": features}


def twin_per_layer_options() -> Dict[str, Dict[str, Any]]:
    # Same world strip, two layers, two integer range depths; default Y-up input
    # convention for both so the only difference is the per-layer extent.
    return {"twin7": {"extents": 7, "y_coord_down": False},
            "twin8": {"extents": 8, "y_coord_down": False}}


def twin_expectations(*, with_repeats: bool = False) -> List[LayerExpectation]:
    result: List[LayerExpectation] = []
    for extent, id_base, golden in ((7, 700, TWIN_GOLDEN_7), (8, 800, TWIN_GOLDEN_8)):
        name = f"twin{extent}"
        contract = Contract(name=name, extent=extent, y_coord_down=False)
        features: List[FeatureExpectation] = []
        for k, ((x, y), wire_point) in enumerate(zip(TWIN_PROBES, golden)):
            features.append(
                FeatureExpectation(
                    feature_id=id_base + k,
                    ftype=wire.GEOM_POINT,
                    vertices=[wire_point],
                    input_coords=[x, y],
                    command_words=point_command_words(wire_point),
                    properties={"role": "twin-probe", "seq": k, "range_depth": extent},
                )
            )
        if with_repeats:
            rx, ry = TWIN_REPEAT_INPUT
            wire_repeat = contract.to_wire(rx, ry)
            for r in range(TWIN_REPEAT_COUNT):
                fid = id_base + 100 + r
                features.append(
                    FeatureExpectation(
                        feature_id=fid,
                        ftype=wire.GEOM_POINT,
                        vertices=[wire_repeat],
                        input_coords=[rx, ry],
                        command_words=point_command_words(wire_repeat),
                        properties={"role": "repeat-measurement", "rep": r, "range_depth": extent},
                    )
                )
        result.append(LayerExpectation(name=name, contract=contract, features=features))
    return result


def twin_scenario() -> Scenario:
    layers = [twin_layer_payload(7, 700), twin_layer_payload(8, 800)]
    return Scenario(
        id="twin-7-8-same-world-halfgrid",
        title="Two layers share one world half-grid strip; extents 7 vs 8 pin absolute points",
        group="per-layer-grid",
        layers=layers,
        per_layer_options=twin_per_layer_options(),
        default_options=None,
        expected=twin_expectations(),
    )


# ---------------------------------------------------------------------------
# Scenario 4: real world coordinates through quantize_bounds near half targets
# ---------------------------------------------------------------------------

def _quantized_half_scenario() -> Scenario:
    layer_name = "q_half_real_world"
    bounds = (0.0, 0.0, 10.0, 10.0)
    contract = Contract(name=layer_name, extent=4096, y_coord_down=False, quantize_bounds=bounds)
    factor = 4096.0 / 10.0
    y_tie_world = 2048.5 / factor  # the world Y that scales to the 2048.5 half tie

    rows: List[Tuple[str, float, float]] = [
        ("q-origin", 0.0, 0.0),
        ("q-corner-max", 10.0, 10.0),
        ("q-mid", 5.0, 5.0),
        ("q-half-tie", y_tie_world, y_tie_world),
        ("q-half-tie-below-eps", y_tie_world - 1e-7, y_tie_world - 1e-7),
        ("q-half-tie-above-eps", y_tie_world + 1e-7, y_tie_world + 1e-7),
        ("q-x-half-tie", y_tie_world, 0.0),  # x uses the same scaled probe
    ]
    features: List[Dict[str, Any]] = []
    expectations: List[FeatureExpectation] = []
    fid = 3000
    for label, x, y in rows:
        features.append(point_feature(fid, x, y, probe=label, kind="quantized-real-sample"))
        expectations.append(
            _point_expectation(fid, contract, x, y, properties={"probe": label, "kind": "quantized-real-sample"})
        )
        fid += 1
    options = {"extents": 4096, "y_coord_down": False, "quantize_bounds": bounds}
    return Scenario(
        id="quantized-half-grid-real-samples",
        title="Real world samples through quantize_bounds at half-cell ties +/- rounding scale",
        group="half-grid-sampling",
        layers=[{"name": layer_name, "features": features}],
        per_layer_options={layer_name: options},
        default_options=None,
        expected=[LayerExpectation(name=layer_name, contract=contract, features=expectations)],
    )


# ---------------------------------------------------------------------------
# Scenario 5: absolute axis direction at tile edges, both conventions
# ---------------------------------------------------------------------------

def axis_edges_scenario() -> Scenario:
    # Y-up world frame quantized into [0,4096] then reflected to MVT Y-down.
    up_name = "axis_yup_edges"
    up_bounds = (0.0, 0.0, 10.0, 10.0)
    up_contract = Contract(up_name, 4096, False, up_bounds)
    up_rows: List[Tuple[int, float, float, Point]] = [
        (4001, 0.0, 0.0, (0, 4096)),    # world min-Y (south) -> wire bottom
        (4002, 10.0, 10.0, (4096, 0)),  # world max-Y (north) -> wire top
        (4003, 5.0, 5.0, (2048, 2048)),
    ]
    up_features = [
        point_feature(fid, x, y, edge=f"up-{fid}") for fid, x, y, _golden in up_rows
    ]
    up_expectations = [
        FeatureExpectation(
            feature_id=fid, ftype=wire.GEOM_POINT, vertices=[golden], input_coords=[x, y],
            command_words=point_command_words(golden), properties={"edge": f"up-{fid}"},
        )
        for fid, x, y, golden in up_rows
    ]

    # Already-Y-down tile-local frame: no reflection; extrema stay put.
    down_name = "axis_ydown_edges"
    down_contract = Contract(down_name, 4096, True, None)
    down_rows: List[Tuple[int, float, float, Point]] = [
        (4101, 0.0, 0.0, (0, 0)),
        (4102, 4096.0, 0.0, (4096, 0)),
        (4103, 0.0, 4096.0, (0, 4096)),
    ]
    down_features = [
        point_feature(fid, x, y, edge=f"down-{fid}") for fid, x, y, _golden in down_rows
    ]
    down_expectations = [
        FeatureExpectation(
            feature_id=fid, ftype=wire.GEOM_POINT, vertices=[golden], input_coords=[x, y],
            command_words=point_command_words(golden), properties={"edge": f"down-{fid}"},
        )
        for fid, x, y, golden in down_rows
    ]

    return Scenario(
        id="axis-edge-orientation-both-conventions",
        title="Edge points pin Y axis direction: Y-up reflection vs native Y-down",
        group="axis",
        layers=[
            {"name": up_name, "features": up_features},
            {"name": down_name, "features": down_features},
        ],
        per_layer_options={
            up_name: {"extents": 4096, "y_coord_down": False, "quantize_bounds": up_bounds},
            down_name: {"extents": 4096, "y_coord_down": True},
        },
        default_options=None,
        expected=[
            LayerExpectation(name=up_name, contract=up_contract, features=up_expectations),
            LayerExpectation(name=down_name, contract=down_contract, features=down_expectations),
        ],
    )


# ---------------------------------------------------------------------------
# Scenarios 6-9: retained short lines vs true rounding-collapse degeneracies
# ---------------------------------------------------------------------------

def short_line_retained_scenario() -> Scenario:
    name = "short_line_kept"
    contract = Contract(name, 4096, True)
    coords = [[100.4, 200.4], [100.6, 200.6]]  # snaps to adjacent distinct cells
    golden = [(100, 200), (101, 201)]
    words = [9, 200, 400, 10, 2, 2]  # decoded command varint words (verified bytes)
    return Scenario(
        id="short-line-retained-distinct-grid",
        title="Very short line whose endpoints snap to adjacent cells is retained with exact points",
        group="short-line-degeneracy",
        layers=[{"name": name, "features": [line_feature(5001, coords, kind="short-retained")]}],
        per_layer_options={name: {"extents": 4096, "y_coord_down": True}},
        default_options=None,
        expected=[
            LayerExpectation(
                name=name,
                contract=contract,
                features=[
                    FeatureExpectation(
                        feature_id=5001,
                        ftype=wire.GEOM_LINESTRING,
                        vertices=golden,
                        input_coords=coords,
                        command_words=words,
                        properties={"kind": "short-retained"},
                    )
                ],
            )
        ],
    )


def short_line_collapsed_scenario() -> Scenario:
    name = "short_line_collapsed"
    contract = Contract(name, 4096, True)
    coords = [[100.4, 200.4], [100.49, 200.49]]  # both round to (100,200)
    return Scenario(
        id="short-line-true-degeneracy-dropped",
        title="Adjacent endpoints that coincide after rounding are a true degeneracy -> feature omitted",
        group="short-line-degeneracy",
        layers=[{"name": name, "features": [line_feature(5002, coords, kind="collapse")]}],
        per_layer_options={name: {"extents": 4096, "y_coord_down": True}},
        default_options=None,
        expected=[LayerExpectation(name=name, contract=contract, features=[], feature_count=0)],
    )


def quantized_short_world_line_scenario() -> Scenario:
    name = "qshort_line_kept"
    bounds = (0.0, 0.0, 10.0, 10.0)
    contract = Contract(name, 4096, False, bounds)
    coords = [[0.0, 0.0], [0.02, 0.02]]  # world-tiny, but fine grid spreads to (0,4096)/(8,4088)
    golden = [(0, 4096), (8, 4088)]
    words = [9, 0, 8192, 10, 16, 15]
    return Scenario(
        id="quantized-short-world-line-retained",
        title="World-short line survives quantization into two adjacent absolute grid cells",
        group="short-line-degeneracy",
        layers=[{"name": name, "features": [line_feature(5003, coords, kind="qshort")]}],
        per_layer_options={name: {"extents": 4096, "y_coord_down": False, "quantize_bounds": bounds}},
        default_options=None,
        expected=[
            LayerExpectation(
                name=name,
                contract=contract,
                features=[
                    FeatureExpectation(
                        feature_id=5003,
                        ftype=wire.GEOM_LINESTRING,
                        vertices=golden,
                        input_coords=coords,
                        command_words=words,
                        properties={"kind": "qshort"},
                    )
                ],
            )
        ],
    )


def quantized_micro_line_collapsed_scenario() -> Scenario:
    name = "qmicro_line_collapsed"
    bounds = (0.0, 0.0, 10.0, 10.0)
    contract = Contract(name, 4096, False, bounds)
    coords = [[0.0, 0.0], [0.001, 0.001]]  # scaled step 0.4096 -> rounds to zero
    return Scenario(
        id="quantized-micro-line-true-degeneracy",
        title="Micro world line collapses to one quantized cell -> omitted per encoder convention",
        group="short-line-degeneracy",
        layers=[{"name": name, "features": [line_feature(5004, coords, kind="qmicro")]}],
        per_layer_options={name: {"extents": 4096, "y_coord_down": False, "quantize_bounds": bounds}},
        default_options=None,
        expected=[LayerExpectation(name=name, contract=contract, features=[], feature_count=0)],
    )


# ---------------------------------------------------------------------------
# Scenario 10: a real Protobuf artifact assembled by the independent writer,
# containing a wire-level zero-delta (true degenerate) line.  Proves the read
# port preserves duplication instead of the old report's "two different points".
# ---------------------------------------------------------------------------

def handcrafted_degenerate_scenario() -> Scenario:
    name = "wire_degenerate_dup"
    contract = Contract(name, 4096, False)
    # MoveTo(5,5), then LineTo(1) with delta (0,0): two identical vertices.
    words = [9, wire.zigzag_encode(5), wire.zigzag_encode(5), 10, 0, 0]
    feature_bytes = wire.build_feature(
        words, ftype=wire.GEOM_LINESTRING, feature_id=5005, tags=[0, 0]
    )
    tile = wire.TileBuilder().add_layer(
        name=name,
        features=[feature_bytes],
        extent=4096,
        version=2,
        keys=["dup"],
        values=[wire.string_value("true-degenerate")],
    ).serialize()
    return Scenario(
        id="handbuilt-wire-zero-delta-duplicate",
        title="Independent Protobuf artifact with a zero-delta line is read as two equal points",
        group="read-port-fidelity",
        layers=[],
        per_layer_options={},
        default_options=None,
        expected=[
            LayerExpectation(
                name=name,
                contract=contract,
                features=[
                    FeatureExpectation(
                        feature_id=5005,
                        ftype=wire.GEOM_LINESTRING,
                        vertices=[(5, 5), (5, 5)],
                        input_coords=None,
                        command_words=words,
                        properties={"dup": "true-degenerate"},
                    )
                ],
            )
        ],
        raw_tile=tile,
    )


def all_scenarios() -> List[Scenario]:
    return [
        _half_matrix_scenario(False),
        _half_matrix_scenario(True),
        twin_scenario(),
        _quantized_half_scenario(),
        axis_edges_scenario(),
        short_line_retained_scenario(),
        short_line_collapsed_scenario(),
        quantized_short_world_line_scenario(),
        quantized_micro_line_collapsed_scenario(),
        handcrafted_degenerate_scenario(),
    ]
