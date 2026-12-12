"""Pytest regression suite for the MVT absolute-grid / axis / degeneracy contract.

These tests are the granular face of ``run_regression.py``; both share
:mod:`regression.engine`, so the CLI report and the pytest results never drift.

Run::

    python3 -m pytest regression/ -v

The checks deliberately read the serialized tile through
:mod:`regression.mvt_wire` (a stdlib-only protobuf wire port), not through
``mapbox_vector_tile.decode`` as the coordinate oracle.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from regression import cases as C  # noqa: E402
from regression import engine  # noqa: E402
from regression import mvt_wire as W  # noqa: E402
from regression.oracle import (  # noqa: E402
    HALF_EPS_TABLE,
    HALF_EVEN_TABLE,
    snap_half_even,
    snap_half_up,
)
from regression.report import build_report, render_text  # noqa: E402


# ---------------------------------------------------------------------------
# Oracle self-consistency: the pinned half-grid arithmetic is the release rule
# ---------------------------------------------------------------------------

def test_pinned_half_even_arithmetic():
    explicit = {
        0.5: 0, 1.5: 2, 2.5: 2, 3.5: 4, 4.5: 4, 5.5: 6, 6.5: 6, 7.5: 8,
        -0.5: 0, -1.5: -2, -2.5: -2,
    }
    for value, expected in explicit.items():
        assert snap_half_even(value) == expected
    for value, expected in HALF_EVEN_TABLE:
        assert snap_half_even(value) == expected
    for value, expected in HALF_EPS_TABLE:
        assert snap_half_even(value) == expected
    # The legacy reversed model really produces the seven/eight grade counts.
    seven = [snap_half_up(k + 0.5) for k in range(7)]
    eight = [snap_half_up(k + 0.5) for k in range(8)]
    assert seven == [1, 2, 3, 4, 5, 6, 7]
    assert eight == [1, 2, 3, 4, 5, 6, 7, 8]


def test_independent_reader_handles_raw_wire_and_rejects_truncation():
    tile = W.TileBuilder().add_layer(
        "x", [W.build_feature(W.point_command(3, 4), W.GEOM_POINT, feature_id=1)], extent=4096
    ).serialize()
    parsed = W.parse_tile(tile)
    assert parsed.layer("x").features[0].geometry.vertices == [(3, 4)]
    with pytest.raises(W.WireError):
        W.parse_tile(tile[: len(tile) - 2])


# ---------------------------------------------------------------------------
# Full gate: every declarative scenario + special suite must be green
# ---------------------------------------------------------------------------

def test_full_regression_gate_is_green():
    results = engine.run_all()
    report = build_report(results)
    bad = [r for r in results if r.status != "PASS"]
    assert not bad, "\n" + render_text(report)
    assert report["summary"]["exit_code"] == 0


def test_report_is_json_serializable_and_carries_triage_classes():
    results = [engine.run_scenario(C.twin_scenario())]
    report = build_report(results)
    encoded = json.dumps(report, ensure_ascii=False, default=str)
    assert "ARTIFACT_COORD" in report["triage_legend"]
    assert "CONFIG_ATTRIBUTION" in report["triage_legend"]
    assert "READBACK_INTERPRETATION" in report["triage_legend"]
    json.loads(encoded)


# ---------------------------------------------------------------------------
# Headline: two layers, same world strip, extents 7 and 8, pinned absolute grid
# ---------------------------------------------------------------------------

def test_twin_seven_eight_layers_have_pinned_absolute_grid():
    result = engine.run_scenario(C.twin_scenario())
    assert result.status == "PASS", render_text(build_report([result]))

    product = engine.load_product()
    data = engine.encode_scenario_artifact(C.twin_scenario(), product)
    tile = W.parse_tile(data)

    l7 = tile.layer("twin7")
    l8 = tile.layer("twin8")
    assert (l7.name, l7.extent, l7.version) == ("twin7", 7, 2)
    assert (l8.name, l8.extent, l8.version) == ("twin8", 8, 2)

    got7 = [l7.feature_by_id(700 + k).geometry.vertices[0] for k in range(8)]
    got8 = [l8.feature_by_id(800 + k).geometry.vertices[0] for k in range(8)]
    assert got7 == list(C.TWIN_GOLDEN_7)
    assert got8 == list(C.TWIN_GOLDEN_8)

    # Half-grid sentinels that distinguish the conventions: exact halves where
    # half-to-even and half-up disagree land on the pinned even cells.
    assert l8.feature_by_id(800).geometry.vertices[0] == (0, 8)   # y=0.5 -> snap 0 -> 8-0
    assert l8.feature_by_id(802).geometry.vertices[0] == (2, 6)  # y=2.5 -> snap 2 -> 8-2
    assert l7.feature_by_id(707).geometry.vertices[0] == (7, -1)     # y=7.5 exceeds depth-7 range


@pytest.mark.parametrize("y_down", [False, True])
def test_half_grid_matrix_absolute_points(y_down):
    scn = C._half_matrix_scenario(y_down)
    result = engine.run_scenario(scn)
    assert result.status == "PASS", render_text(build_report([result]))
    layer_name = scn.expected[0].name
    product = engine.load_product()
    tile = W.parse_tile(engine.encode_scenario_artifact(scn, product))
    layer = tile.layer(layer_name)
    for fe in scn.expected[0].features:
        wf = layer.feature_by_id(fe.feature_id)
        assert wf.geometry.vertices == fe.vertices
        assert wf.geometry.words == fe.command_words


def test_quantized_half_samples_resolve_through_real_pipeline():
    scn = C._quantized_half_scenario()
    result = engine.run_scenario(scn)
    assert result.status == "PASS", render_text(build_report([result]))
    metrics = result.observations
    assert metrics["artifact_bytes"] > 0
    # The near-tie real samples must land on the cells the independent contract
    # computes with the same factor-first float arithmetic.
    layer_name = scn.expected[0].name
    product = engine.load_product()
    tile = W.parse_tile(engine.encode_scenario_artifact(scn, product))
    layer = tile.layer(layer_name)
    by_label = {
        wf.properties["probe"]: wf.geometry.vertices[0]
        for wf in layer.features
    }
    assert by_label["q-origin"] == (0, 4096)
    assert by_label["q-corner-max"] == (4096, 0)
    assert by_label["q-mid"] == (2048, 2048)
    # The real half-tie (factor-first float arithmetic lands on 2048.5 ->
    # half-to-even 2048) and the +/-1e-7-world neighbours straddle the cell:
    # below/at tie stay on 2048, above resolves to 2049 (wire Y mirrors).
    assert by_label["q-half-tie"] == (2048, 2048)
    assert by_label["q-half-tie-below-eps"] == (2048, 2048)
    assert by_label["q-half-tie-above-eps"] == (2049, 2047)
    # The three around the 2048.5 scaled tie are distinct/adjacent as pinned by
    # the oracle run; assert they are exactly the contract values.
    contract = scn.expected[0].contract
    for label in ("q-half-tie", "q-half-tie-below-eps", "q-half-tie-above-eps"):
        row = next(r for r in C._quantized_half_scenario().layers[0]["features"]
                   if r["properties"]["probe"] == label)
        x, y = row["geometry"]["coordinates"]
        assert by_label[label] == contract.to_wire(x, y)


def test_axis_edge_orientation_is_absolute_not_roundtrip_relative():
    result = engine.run_scenario(C.axis_edges_scenario())
    assert result.status == "PASS", render_text(build_report([result]))
    product = engine.load_product()
    tile = W.parse_tile(engine.encode_scenario_artifact(C.axis_edges_scenario(), product))
    up = tile.layer("axis_yup_edges")
    down = tile.layer("axis_ydown_edges")
    assert up.feature_by_id(4001).geometry.vertices[0] == (0, 4096)
    assert up.feature_by_id(4002).geometry.vertices[0] == (4096, 0)
    assert down.feature_by_id(4101).geometry.vertices[0] == (0, 0)
    assert down.feature_by_id(4103).geometry.vertices[0] == (0, 4096)


# ---------------------------------------------------------------------------
# Short lines: retained adjacent cells vs true rounding collapse
# ---------------------------------------------------------------------------

def test_retained_short_line_has_exact_command_stream():
    scn = C.short_line_retained_scenario()
    result = engine.run_scenario(scn)
    assert result.status == "PASS", render_text(build_report([result]))
    product = engine.load_product()
    tile = W.parse_tile(engine.encode_scenario_artifact(scn, product))
    wf = tile.layer("short_line_kept").feature_by_id(5001)
    assert wf.geometry.vertices == [(100, 200), (101, 201)]
    assert wf.geometry.words == [9, 200, 400, 10, 2, 2]
    assert list(wf.geometry_raw) == [9, 200, 1, 144, 3, 10, 2, 2]


@pytest.mark.parametrize("scn_factory,layer_name", [
    (C.short_line_collapsed_scenario, "short_line_collapsed"),
    (C.quantized_micro_line_collapsed_scenario, "qmicro_line_collapsed"),
])
def test_true_degenerate_lines_are_omitted_per_encoder_convention(scn_factory, layer_name):
    scn = scn_factory()
    result = engine.run_scenario(scn)
    assert result.status == "PASS", render_text(build_report([result]))
    product = engine.load_product()
    data = engine.encode_scenario_artifact(scn, product)
    tile = W.parse_tile(data)
    layer = tile.layer(layer_name)
    assert layer.features == []
    # The layer message itself is still a valid MVT layer with its extent.
    assert layer.extent == 4096
    # The product decoder agrees there are no features (the old report's claim
    # of "two different points" cannot arise from the real artifact).
    decoded = product["decode"](data, per_layer_options={layer_name: {"y_coord_down": True}})
    assert decoded[layer_name]["features"] == []


def test_handbuilt_wire_zero_delta_is_read_as_duplicate_pair():
    scn = C.handcrafted_degenerate_scenario()
    result = engine.run_scenario(scn)
    assert result.status == "PASS", render_text(build_report([result]))
    tile = W.parse_tile(scn.raw_tile)
    wf = tile.layer("wire_degenerate_dup").feature_by_id(5005)
    assert wf.geometry.vertices == [(5, 5), (5, 5)]
    assert wf.geometry.paths[0].has_zero_step is True
    assert wf.geometry.duplicate_point_counts() == {(5, 5): 2}
    # The product decoder, reading the same bytes with matched convention, also
    # preserves the duplicated vertex after the inverse Y reflection.
    product = engine.load_product()
    decoded = product["decode"](scn.raw_tile, per_layer_options={"wire_degenerate_dup": {"y_coord_down": False}})
    coords = decoded["wire_degenerate_dup"]["features"][0]["geometry"]["coordinates"]
    assert coords == [[5, 4091], [5, 4091]]


# ---------------------------------------------------------------------------
# Per-layer option isolation
# ---------------------------------------------------------------------------

def test_per_layer_option_isolation_check_green_and_hashes_prove_it():
    result = engine.run_isolation_check()
    assert result.status == "PASS", render_text(build_report([result]))
    hashes = result.observations["layer_raw_sha256"]
    assert hashes["optA_iso_b"] == hashes["base_iso_b"]
    assert hashes["optBext_iso_a"] == hashes["base_iso_a"]
    assert hashes["optBy_iso_a"] == hashes["base_iso_a"]


# ---------------------------------------------------------------------------
# Noise expansion anchors
# ---------------------------------------------------------------------------

def test_noise_expansion_metrics_are_anchored_to_key_grid_and_layer_count():
    result = engine.run_noise_anchor_check()
    assert result.status == "PASS", render_text(build_report([result]))
    m = result.observations["metrics"]
    assert m["layers_expanded"] == 18
    assert m["decoy_layers"] == 16 and m["decoy_features_per_layer"] == 48
    assert m["key_geometry_command_bytes"] == m["expected_key_geometry_command_bytes"] == 72
    assert m["key_vertex_observations"] == 24
    assert m["peaks_by_key_layer"] == {"twin7": 7, "twin8": 8}
    assert m["key_layer_count"] == 2
    assert m["repeat_multiplicity_twin7_(4,5)"] == 4
    assert m["repeat_multiplicity_twin8_(4,6)"] == 4
    assert m["expansion_byte_delta"] > 0
    # The tile-wide peak includes decoys and must not be the reference peak.
    assert m["tile_wide_peak_including_decoys"] == 4096


# ---------------------------------------------------------------------------
# Reverse-configuration contrast (the blind-spot demonstration)
# ---------------------------------------------------------------------------

def test_reverse_contrast_pins_seven_eight_grades_and_sentinels():
    result = engine.run_reverse_contrast_check()
    assert result.status == "PASS", render_text(build_report([result]))
    c = result.observations["contrast"]
    assert c["legacy_half_up_seven_grades"] == [1, 2, 3, 4, 5, 6, 7]
    assert c["legacy_half_up_eight_grades"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert c["rounding_model_divergence_indices"] == [0, 2, 4, 6]
    assert c["axis_model_divergence_indices"] == [0, 1, 2, 5, 6, 7]
    assert c["actual_independent_wire_table"] == list(C.TWIN_GOLDEN_8)


# ---------------------------------------------------------------------------
# Independent read port vs the standards-generated protobuf runtime
# ---------------------------------------------------------------------------

def test_independent_reader_matches_generated_pb2_on_twin_tile():
    product = engine.load_product()
    scn = C.twin_scenario()
    data = engine.encode_scenario_artifact(scn, product)
    tile = W.parse_tile(data)
    discrepancies = engine.pb2_crosscheck(data, tile, product["pb2"])
    assert discrepancies == [], json.dumps(discrepancies, indent=2, default=str)


def test_readback_interpretation_is_distinct_from_artifact_fault(monkeypatch):
    """Wire + pb2 are correct, but the product decoder witness mis-reads ->
    the report must localise the failure to READBACK_INTERPRETATION only."""
    product = engine.load_product()
    real_decode = product["decode"]

    def faulty_decode(data, per_layer_options=None, default_options=None, **kwargs):
        decoded = real_decode(data, per_layer_options=per_layer_options, default_options=default_options, **kwargs)
        # Corrupt exactly one decoded coordinate of twin8 feature id 800.
        feat = next(f for f in decoded["twin8"]["features"] if f["id"] == 800)
        feat["geometry"]["coordinates"][1] += 1
        return decoded

    monkeypatch.setitem(engine._PRODUCT, "decode", faulty_decode)
    result = engine.run_scenario(C.twin_scenario())
    readback_findings = [f for f in result.findings if f.klass == "READBACK_INTERPRETATION" and f.severity == "FAIL"]
    grid_findings = [f for f in result.findings if f.check.startswith("absolute-grid") and f.severity == "FAIL"]
    assert grid_findings == []  # the artifact itself is still correct
    assert any("decoder-witness:twin8:800" in f.check for f in readback_findings)
    assert result.status == "FAIL"


def test_classifier_names_opposite_axis_as_config_attribution():
    from regression.oracle import Contract, classify_coordinate_failure

    golden = [(0, 8), (1, 6), (2, 6)]
    declared = Contract("twin8", extent=8, y_coord_down=False)
    doubled = [(x, 8 - wy) for x, wy in golden]  # E - wire_y = the un-flipped table
    klass, _hint, _evidence = classify_coordinate_failure(
        declared=declared, actual_wire=doubled, declared_golden=golden, extent_metadata=8
    )
    assert klass == "CONFIG_ATTRIBUTION"
    # A table matching no convention is a genuine artifact-coordinate fault.
    weird = [(0, 3), (1, 9), (2, 1)]
    klass2, _h, _e = classify_coordinate_failure(
        declared=declared, actual_wire=weird, declared_golden=golden, extent_metadata=8
    )
    assert klass2 == "ARTIFACT_COORD"
