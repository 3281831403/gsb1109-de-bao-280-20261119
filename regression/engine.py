"""Execution engine: encode the real artifact, read it through the independent
port, compare against the contract oracle, and assemble classified findings.

Three interpretation paths are kept apart on purpose:

1. :mod:`regression.mvt_wire` -- the independent stdlib wire reader (reference).
2. the shipped generated ``vector_tile_pb2`` runtime -- a structural second
   Protobuf read port (raw field/command words only, no geometry logic).
3. ``mapbox_vector_tile.decode`` -- the product's own decoder, used as a
   diagnostic witness whose matched-convention output must invert the contract.
"""

from __future__ import annotations

import hashlib
import random
import time
from collections import Counter
from typing import Any, Callable, Dict, List, Optional, Tuple

from regression import cases as cases_mod
from regression import de280_scene
from regression import mvt_wire as wire
from regression.oracle import (
    LEGACY_HALF_UP_EIGHT,
    LEGACY_HALF_UP_SEVEN,
    classify_coordinate_failure,
    snap_half_even,
    snap_half_up,
)
from regression.report import CaseResult, Class

# Pinned twin golden tables live in cases; reused by the contrast suite.
from regression.cases import (
    TWIN_GOLDEN_8,
    TWIN_REPEAT_COUNT,
    TWIN_PROBES,
    twin_layer_payload,
    twin_per_layer_options,
    twin_expectations,
)


_PRODUCT: Optional[Dict[str, Any]] = None
_PRODUCT_ERROR: Optional[Exception] = None


def load_product() -> Dict[str, Any]:
    """Import the released package under test and its generated pb2 module."""
    global _PRODUCT, _PRODUCT_ERROR
    if _PRODUCT is not None:
        return _PRODUCT
    if _PRODUCT_ERROR is not None:
        raise _PRODUCT_ERROR
    try:
        import mapbox_vector_tile as mvt
        from mapbox_vector_tile.Mapbox import vector_tile_pb2 as pb2

        _PRODUCT = {"module": mvt, "encode": mvt.encode, "decode": mvt.decode, "pb2": pb2}
        return _PRODUCT
    except Exception as exc:  # pragma: no cover - environment reporting
        _PRODUCT_ERROR = exc
        raise


# ---------------------------------------------------------------------------
# pb2 structural cross-read (independent schema runtime, raw fields only)
# ---------------------------------------------------------------------------

def _pb2_scalar_value(value: Any) -> Tuple[str, Any]:
    for candidate, kind in (
        ("string_value", "string"),
        ("bool_value", "bool"),
        ("int_value", "int"),
        ("uint_value", "uint"),
        ("sint_value", "sint"),
        ("double_value", "double"),
        ("float_value", "float"),
    ):
        if value.HasField(candidate):
            raw = getattr(value, candidate)
            if kind == "sint":
                raw = wire.zigzag_decode(raw)
            return kind, raw
    return "unknown", None


def pb2_crosscheck(data: bytes, tile: wire.WireTile, pb2_module: Any) -> List[Dict[str, Any]]:
    """Compare the hand-rolled reader's raw structure with the generated schema."""
    discrepancies: List[Dict[str, Any]] = []
    try:
        proto_tile = pb2_module.tile()
        proto_tile.ParseFromString(data)
    except Exception as exc:
        discrepancies.append(
            {"check": "pb2-parse", "detail": f"generated pb2 rejected bytes: {type(exc).__name__}: {exc}"}
        )
        return discrepancies

    pb_layers = list(proto_tile.layers)
    if len(pb_layers) != len(tile.layers):
        discrepancies.append(
            {"check": "layer-count", "independent": len(tile.layers), "pb2": len(pb_layers)}
        )
    for idx, (wl, pl) in enumerate(zip(tile.layers, pb_layers)):
        tag = f"layer[{idx}]={wl.name!r}"
        if wl.name != pl.name:
            discrepancies.append({"check": f"{tag}.name", "reader": wl.name, "pb2": pl.name})
        if wl.version != pl.version:
            discrepancies.append({"check": f"{tag}.version", "reader": wl.version, "pb2": pl.version})
        if wl.extent != pl.extent:
            discrepancies.append({"check": f"{tag}.extent", "reader": wl.extent, "pb2": pl.extent})
        if list(wl.keys) != list(pl.keys):
            discrepancies.append({"check": f"{tag}.keys", "reader": wl.keys, "pb2": list(pl.keys)})
        pb_values = [_pb2_scalar_value(v) for v in pl.values]
        if wl.values != pb_values:
            discrepancies.append(
                {"check": f"{tag}.values", "reader": wl.values, "pb2": pb_values}
            )
        pb_features = list(pl.features)
        if len(wl.features) != len(pb_features):
            discrepancies.append(
                {"check": f"{tag}.feature-count", "reader": len(wl.features), "pb2": len(pb_features)}
            )
        for fi, (wf, pf) in enumerate(zip(wl.features, pb_features)):
            ftag = f"{tag}.feature[{fi}](id={wf.id})"
            if wf.id != (pf.id if pf.HasField("id") else None):
                # proto3-ish default handling: the shipped proto is proto2 with
                # optional id; absent id reads 0 via HasField False.
                if not (wf.id is None and not pf.HasField("id")):
                    discrepancies.append({"check": f"{ftag}.id", "reader": wf.id, "pb2": pf.id})
            if wf.type != pf.type:
                discrepancies.append({"check": f"{ftag}.type", "reader": wf.type, "pb2": pf.type})
            if list(wf.tags) != list(pf.tags):
                discrepancies.append({"check": f"{ftag}.tags", "reader": wf.tags, "pb2": list(pf.tags)})
            if list(wf.geometry.words) != list(pf.geometry):
                discrepancies.append(
                    {
                        "check": f"{ftag}.geometry-words",
                        "reader": wf.geometry.words,
                        "pb2": list(pf.geometry),
                    }
                )
    return discrepancies


# ---------------------------------------------------------------------------
# Scenario execution
# ---------------------------------------------------------------------------

def encode_scenario_artifact(scn: cases_mod.Scenario, product: Dict[str, Any]) -> bytes:
    if scn.raw_tile is not None:
        return scn.raw_tile
    return product["encode"](
        scn.layers,
        per_layer_options=scn.per_layer_options,
        default_options=scn.default_options,
    )


def _decode_witness(
    data: bytes, scn: cases_mod.Scenario, decode_fn: Callable[..., Any]
) -> Optional[Dict[str, Any]]:
    per_layer = {le.name: {"y_coord_down": le.contract.y_coord_down, "geojson": True} for le in scn.expected}
    try:
        return decode_fn(data, per_layer_options=per_layer)
    except Exception as exc:
        return {"__decode_error__": f"{type(exc).__name__}: {exc}"}


def _decoded_feature(decoded: Dict[str, Any], layer_name: str, feature_id: Optional[int]) -> Optional[Dict[str, Any]]:
    if "__decode_error__" in decoded:
        return None
    layer = decoded.get(layer_name)
    if not layer:
        return None
    for feature in layer.get("features", []):
        if feature.get("id") == feature_id:
            return feature
    # Features without ids fall back to positional order handled by caller.
    return None


def run_scenario(scn: cases_mod.Scenario) -> CaseResult:
    result = CaseResult(case_id=scn.id, title=scn.title, group=scn.group)
    start = time.perf_counter()
    try:
        product = load_product()
    except Exception as exc:
        result.status = "ERROR"
        result.fail(
            "product-import",
            Class.ENVIRONMENT,
            f"cannot import the mapbox_vector_tile under test: {type(exc).__name__}: {exc}",
            hint="Install the package dependencies (shapely, protobuf, pyclipper) and run from the repo root.",
        )
        result.duration_ms = (time.perf_counter() - start) * 1000
        return result

    try:
        data = encode_scenario_artifact(scn, product)
        result.observations["artifact_bytes"] = len(data)

        try:
            tile = wire.parse_tile(data)
        except wire.WireError as exc:
            pb2_disc = pb2_crosscheck(data, wire.WireTile(raw=data, layers=[]), product["pb2"])
            # If pb2 itself parses fine, our reader is the defective port.
            pb2_ok = not any(d["check"] == "pb2-parse" for d in pb2_disc)
            result.fail(
                "independent-wire-parse",
                Class.HARNESS_READER if pb2_ok else Class.ARTIFACT_COORD,
                f"independent Protobuf read port could not interpret the artifact: {exc}",
                evidence={"pb2_crosscheck": pb2_disc},
                hint="A parse failure here localises to the read port (or a corrupt artifact); "
                "the pb2 structural cross-check disambiguates.",
            )
            result.duration_ms = (time.perf_counter() - start) * 1000
            return result

        result.observations["layers_on_wire"] = [layer.name for layer in tile.layers]

        for disc in pb2_crosscheck(data, tile, product["pb2"]):
            result.fail(
                "pb2-schema-crosscheck",
                Class.HARNESS_READER,
                f"independent reader disagrees with the generated Protobuf schema runtime: {disc['check']}",
                expected=disc.get("pb2"),
                actual=disc.get("reader"),
                evidence=disc,
                hint="The hand-rolled wire reader must match the standards-generated reader on raw fields.",
            )

        decoded = _decode_witness(data, scn, product["decode"])

        for le in scn.expected:
            _check_layer_expectation(result, le, tile, decoded)

        wire_summary = []
        for le in scn.expected:
            if not tile.has_layer(le.name):
                wire_summary.append(f"{le.name}(ABSENT)")
                continue
            wl = tile.layer(le.name)
            points = [p for f in wl.features for p in f.geometry.vertices]
            wire_summary.append(
                f"{le.name}(ext={wl.extent},n={len(wl.features)},"
                f"pts={points[:12]}{'...' if len(points) > 12 else ''})"
            )
        result.observations["wire_summary"] = " | ".join(wire_summary)

    except Exception as exc:  # noqa: BLE001 - the report must survive any scenario bug
        result.status = "ERROR"
        import traceback

        result.fail(
            "scenario-execution",
            Class.HARNESS_READER,
            f"regression engine raised {type(exc).__name__}: {exc}",
            evidence={"traceback": traceback.format_exc()[-2000:]},
        )
    result.duration_ms = (time.perf_counter() - start) * 1000
    return result


def _check_layer_expectation(
    result: CaseResult,
    le: cases_mod.LayerExpectation,
    tile: wire.WireTile,
    decoded: Optional[Dict[str, Any]],
) -> None:
    try:
        wl = tile.layer(le.name)
    except KeyError:
        result.fail(
            f"layer-presence:{le.name}",
            Class.ARTIFACT_COORD,
            f"expected layer {le.name!r} is absent from the serialized tile",
            expected=[le.name],
            actual=[layer.name for layer in tile.layers],
            hint="The encoder dropped the whole layer or attached the data to another layer name.",
        )
        return

    if le.version is not None and wl.version != le.version:
        result.fail(
            f"layer-version:{le.name}",
            Class.ARTIFACT_COORD,
            f"layer {le.name!r} version is {wl.version}, expected {le.version}",
            expected=le.version,
            actual=wl.version,
        )

    if wl.extent != le.contract.extent:
        result.fail(
            f"layer-extent:{le.name}",
            Class.CONFIG_ATTRIBUTION,
            f"layer {le.name!r} carries extent={wl.extent} on the wire but the declared "
            f"contract uses {le.contract.extent}",
            expected=le.contract.extent,
            actual=wl.extent,
            evidence={"layer_raw_sha256": hashlib.sha256(wl.raw).hexdigest()[:16]},
            hint="Per-layer extents option was not attributed to this layer; check per_layer_options wiring.",
        )

    expected_count = le.feature_count if le.feature_count is not None else len(le.features)
    if len(wl.features) != expected_count:
        result.fail(
            f"feature-count:{le.name}",
            Class.ARTIFACT_COORD,
            f"layer {le.name!r} has {len(wl.features)} features on the wire, expected {expected_count}",
            expected=expected_count,
            actual=len(wl.features),
            evidence={
                "feature_ids": [f.id for f in wl.features],
                "feature_field_present": any(
                    rf.field == wire.F_LAYER_FEATURES for rf in wire.iter_fields(wl.raw)
                ),
            },
            hint="A sub-grid/degenerate geometry may have been silently omitted, or an unexpected feature was emitted.",
        )

    for fe in le.features:
        wf = _select_wire_feature(wl, fe)
        if wf is None:
            result.fail(
                f"feature-presence:{le.name}:{fe.feature_id}",
                Class.ARTIFACT_COORD,
                f"expected feature id={fe.feature_id} (marker={fe.select_by_marker}) missing in layer {le.name!r}",
                expected=fe.feature_id,
                actual=[f.id for f in wl.features],
            )
            continue

        if wf.type != fe.ftype:
            result.fail(
                f"feature-type:{le.name}:{fe.feature_id}",
                Class.ARTIFACT_COORD,
                f"feature {fe.feature_id} type {wf.type} != expected {fe.ftype}",
                expected=fe.ftype,
                actual=wf.type,
            )

        actual_vertices = wf.geometry.vertices
        grid_ok = actual_vertices == fe.vertices
        if not grid_ok:
            klass, hint, evidence = classify_coordinate_failure(
                declared=le.contract,
                actual_wire=actual_vertices,
                declared_golden=fe.vertices,
                extent_metadata=wl.extent,
            )
            result.fail(
                f"absolute-grid:{le.name}:{fe.feature_id}",
                klass,
                f"feature {fe.feature_id} in layer {le.name!r} does not sit on the declared absolute grid",
                expected=fe.vertices,
                actual=actual_vertices,
                evidence={
                    **evidence,
                    "layer": le.name,
                    "declared_contract": {
                        "extent": le.contract.extent,
                        "y_coord_down": le.contract.y_coord_down,
                        "quantize_bounds": le.contract.quantize_bounds,
                    },
                    "geometry_raw_hex": wf.geometry_raw.hex(),
                },
                hint=hint,
            )

        if fe.command_words is not None and wf.geometry.words != fe.command_words:
            result.fail(
                f"command-stream:{le.name}:{fe.feature_id}",
                Class.ARTIFACT_COORD,
                f"feature {fe.feature_id} command/varint stream differs from the independently built golden",
                expected=fe.command_words,
                actual=wf.geometry.words,
                evidence={"geometry_raw_hex": wf.geometry_raw.hex()},
                hint="Check command encoding, repeat counts and zig-zag deltas (not just reconstructed points).",
            )

        if fe.properties:
            for key, value in fe.properties.items():
                if wf.properties.get(key) != value:
                    result.fail(
                        f"property:{le.name}:{fe.feature_id}:{key}",
                        Class.CONFIG_ATTRIBUTION,
                        f"feature {fe.feature_id} property {key!r}={value!r} not read back as such",
                        expected=value,
                        actual=wf.properties.get(key),
                        evidence={"parsed_properties": wf.properties},
                        hint="Tag/value dictionary attribution may be shifted between features.",
                    )

        _check_decoder_witness(result, le, fe, decoded, grid_ok=grid_ok)


def _select_wire_feature(wl: wire.WireLayer, fe: cases_mod.FeatureExpectation) -> Optional[wire.WireFeature]:
    if fe.feature_id is not None:
        found = wl.feature_by_id(fe.feature_id)
        if found is not None:
            return found
    if fe.select_by_marker is not None:
        key, value = fe.select_by_marker
        return wl.feature_by_marker(key, value)
    # Positional fallback: callers that omit ids rely on declaration order.
    idx = getattr(fe, "_ordinal", None)
    if idx is not None and idx < len(wl.features):
        return wl.features[idx]
    return None


def _check_decoder_witness(
    result: CaseResult,
    le: cases_mod.LayerExpectation,
    fe: cases_mod.FeatureExpectation,
    decoded: Optional[Dict[str, Any]],
    *,
    grid_ok: bool,
) -> None:
    if decoded is None:
        return
    if "__decode_error__" in decoded:
        result.fail(
            f"decoder-witness:{le.name}:{fe.feature_id}",
            Class.READBACK_INTERPRETATION,
            "the product decoder raised while re-reading the independent-reader-valid artifact",
            actual=decoded["__decode_error__"],
        )
        return
    df = _decoded_feature(decoded, le.name, fe.feature_id)
    if df is None:
        result.warn(
            f"decoder-witness:{le.name}:{fe.feature_id}",
            Class.READBACK_INTERPRETATION,
            "product decoder did not return the feature by id (id may be unset/zero)",
        )
        return

    expected_frame = [le.contract.inverse_wire_to_input_frame(p) for p in fe.vertices]
    geom = df.get("geometry") or {}
    coords = geom.get("coordinates")
    if fe.ftype == wire.GEOM_POINT:
        actual_frame = [tuple(coords)] if coords is not None else None
        expected_compare = [tuple(expected_frame[0])]
    else:
        actual_frame = [tuple(c) for c in (coords or [])]
        expected_compare = [tuple(p) for p in expected_frame]

    if actual_frame == expected_compare:
        return

    if not grid_ok:
        # The independent read already rejected the artifact grid; the decoder
        # is merely inverting those wrong bytes.  Keep this as context, not a
        # second root cause, so triage stays unambiguous.
        result.info(
            f"decoder-witness:{le.name}:{fe.feature_id}",
            "decoder output differs from the contract inverse, but the independent grid check "
            "already failed; treat this as a consequence of the artifact/config fault above",
            expected=expected_compare,
            actual=actual_frame,
        )
        return

    result.fail(
        f"decoder-witness:{le.name}:{fe.feature_id}",
        Class.READBACK_INTERPRETATION,
        "independent wire golden is correct (and pb2 agrees) but the product decoder's matched-"
        "convention interpretation does not invert the declared axis/extent mapping",
        expected=expected_compare,
        actual=actual_frame,
        evidence={"decode_options": {"y_coord_down": le.contract.y_coord_down}},
        hint="The bytes are right per the independent reader; the discrepancy is in the readback path.",
    )


# ---------------------------------------------------------------------------
# Special suite: per-layer option isolation
# ---------------------------------------------------------------------------

def run_isolation_check() -> CaseResult:
    res = CaseResult(
        "per-layer-option-isolation",
        "An option covering only one layer must not change the sibling layer's bytes",
        "isolation",
    )
    start = time.perf_counter()
    try:
        product = load_product()
    except Exception as exc:
        res.status = "ERROR"
        res.fail("product-import", Class.ENVIRONMENT, str(exc))
        return res

    layer_a = {"name": "iso_a", "features": [cases_mod.point_feature(6001, 1.5, 2.5, which="a")]}
    layer_b = {"name": "iso_b", "features": [cases_mod.point_feature(6002, 7.0, 9.0, which="b")]}
    default_opts = {"extents": 4096}

    def encode_variant(per_layer: Dict[str, Dict[str, Any]]) -> wire.WireTile:
        data = product["encode"]([layer_a, layer_b], per_layer_options=per_layer, default_options=default_opts)
        return wire.parse_tile(data)

    try:
        base = encode_variant({})
        opt_a_y = encode_variant({"iso_a": {"y_coord_down": True}})
        opt_b_ext = encode_variant({"iso_b": {"extents": 8}})
        opt_b_y = encode_variant({"iso_b": {"y_coord_down": True}})

        base_a_raw = base.layer("iso_a").raw
        base_b_raw = base.layer("iso_b").raw
        res.observations["layer_raw_sha256"] = {
            "base_iso_a": hashlib.sha256(base_a_raw).hexdigest()[:16],
            "base_iso_b": hashlib.sha256(base_b_raw).hexdigest()[:16],
            "optA_iso_b": hashlib.sha256(opt_a_y.layer("iso_b").raw).hexdigest()[:16],
            "optBext_iso_a": hashlib.sha256(opt_b_ext.layer("iso_a").raw).hexdigest()[:16],
            "optBy_iso_a": hashlib.sha256(opt_b_y.layer("iso_a").raw).hexdigest()[:16],
        }

        # Experiment 1: y_coord_down only on A -> B's serialized layer identical.
        if opt_a_y.layer("iso_b").raw != base_b_raw:
            res.fail(
                "sibling-byte-isolation:y-on-A",
                Class.CONFIG_ATTRIBUTION,
                "setting y_coord_down on iso_a changed the serialized bytes of iso_b",
                expected=hashlib.sha256(base_b_raw).hexdigest(),
                actual=hashlib.sha256(opt_a_y.layer("iso_b").raw).hexdigest(),
                evidence={"base_b_len": len(base_b_raw), "variant_b_len": len(opt_a_y.layer("iso_b").raw)},
                hint="Per-layer options are leaking across layers (shared mutable option state?).",
            )
        else:
            res.info("sibling-byte-isolation:y-on-A", "iso_b raw layer bytes unchanged when only iso_a gets y_coord_down=True")

        a_y = opt_a_y.layer("iso_a")
        a_vertices = a_y.features[0].geometry.vertices
        if a_y.extent != 4096 or a_vertices != [(2, 2)]:
            res.fail(
                "target-option-effect:y-on-A",
                Class.CONFIG_ATTRIBUTION,
                f"iso_a with y_coord_down=True should carry extent 4096 and wire point (2,2); got ext={a_y.extent}, pts={a_vertices}",
                expected={"extent": 4096, "vertices": [(2, 2)]},
                actual={"extent": a_y.extent, "vertices": a_vertices},
            )

        # Experiment 2: extents=8 only on B -> A unchanged.
        if opt_b_ext.layer("iso_a").raw != base_a_raw:
            res.fail(
                "sibling-byte-isolation:extent-on-B",
                Class.CONFIG_ATTRIBUTION,
                "setting extents=8 on iso_b changed iso_a's serialized bytes",
                expected=hashlib.sha256(base_a_raw).hexdigest(),
                actual=hashlib.sha256(opt_b_ext.layer("iso_a").raw).hexdigest(),
            )
        b_ext = opt_b_ext.layer("iso_b")
        b_vertices = b_ext.features[0].geometry.vertices
        if b_ext.extent != 8 or b_vertices != [(7, -1)]:
            res.fail(
                "target-option-effect:extent-on-B",
                Class.CONFIG_ATTRIBUTION,
                f"iso_b with extents=8 (default Y-up) should carry extent 8 and wire point (7,-1); got ext={b_ext.extent}, pts={b_vertices}",
                expected={"extent": 8, "vertices": [(7, -1)]},
                actual={"extent": b_ext.extent, "vertices": b_vertices},
                hint="The layer's extent metadata and its Y reflection must use the same per-layer option.",
            )

        # Experiment 3: y toggle only on B -> A unchanged again; B no-flip mapping.
        if opt_b_y.layer("iso_a").raw != base_a_raw:
            res.fail(
                "sibling-byte-isolation:y-on-B",
                Class.CONFIG_ATTRIBUTION,
                "setting y_coord_down=True on iso_b changed iso_a's serialized bytes",
            )
        b_y = opt_b_y.layer("iso_b")
        b_y_vertices = b_y.features[0].geometry.vertices
        if b_y.extent != 4096 or b_y_vertices != [(7, 9)]:
            res.fail(
                "target-option-effect:y-on-B",
                Class.CONFIG_ATTRIBUTION,
                f"iso_b with y_coord_down=True should wire (7,9); got ext={b_y.extent}, pts={b_y_vertices}",
                expected={"extent": 4096, "vertices": [(7, 9)]},
                actual={"extent": b_y.extent, "vertices": b_y_vertices},
            )

        res.observations["verified_invariants"] = [
            "y_coord_down on iso_a leaves iso_b byte-identical",
            "extents=8 on iso_b leaves iso_a byte-identical",
            "y_coord_down on iso_b leaves iso_a byte-identical",
            "each overridden layer's own absolute grid matches its option contract",
        ]
    except Exception as exc:  # noqa: BLE001
        res.status = "ERROR"
        import traceback

        res.fail("isolation-execution", Class.HARNESS_READER, f"{type(exc).__name__}: {exc}",
                 evidence={"traceback": traceback.format_exc()[-1500:]})
    res.duration_ms = (time.perf_counter() - start) * 1000
    return res


# ---------------------------------------------------------------------------
# Special suite: irrelevant-feature expansion + anchored byte/duplicate/peak metrics
# ---------------------------------------------------------------------------

def _lcg_values(seed: int, count: int) -> List[float]:
    state = seed & 0xFFFFFFFF
    out: List[float] = []
    for _ in range(count):
        state = (1103515245 * state + 12345) & 0xFFFFFFFF
        out.append(state / 0xFFFFFFFF)
    return out


def _build_expanded_layers() -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, set]]:
    key_layers = [twin_layer_payload(7, 700, with_repeats=True), twin_layer_payload(8, 800, with_repeats=True)]
    key_ids: Dict[str, set] = {"twin7": set(range(700, 708)) | {800, 801, 802, 803},
                               "twin8": set(range(800, 808)) | {900, 901, 902, 903}}

    # Distractor features INSIDE the key layers (same layer, irrelevant content).
    for layer, extent, id_base in ((key_layers[0], 7, 7600), (key_layers[1], 8, 8600)):
        rng = random.Random(extent * 991)
        for j in range(32):
            layer["features"].append(
                cases_mod.point_feature(
                    id_base + j,
                    round(rng.uniform(0, extent), 3),
                    round(rng.uniform(0, extent), 3),
                    role="irrelevant-noise",
                    noise_index=j,
                )
            )

    # Whole decoy layers of mixed features far outside the key grid story.
    decoy_count = 16
    per_layer = twin_per_layer_options()
    for li in range(decoy_count):
        name = f"noise_layer_{li:02d}"
        features: List[Dict[str, Any]] = []
        values = _lcg_values(1000 + li, 48 * 4)
        for j in range(48):
            fid = 90000 + li * 1000 + j
            x = 1 + values[4 * j] * 4094
            y = 1 + values[4 * j + 1] * 4094
            if j % 3 == 0:
                features.append(
                    cases_mod.point_feature(
                        fid, round(x, 4), round(y, 4),
                        role="decoy", layer=li, idx=j, ok=(j % 2 == 0), score=round(values[4 * j + 2] * 100, 3),
                    )
                )
            else:
                dx = 2 + values[4 * j + 2] * 40
                dy = 2 + values[4 * j + 3] * 40
                features.append(
                    cases_mod.line_feature(
                        fid,
                        [[round(x, 4), round(y, 4)], [round(min(4096, x + dx), 4), round(min(4096, y + dy), 4)]],
                        role="decoy-line", layer=li, idx=j,
                    )
                )
        key_layers.append({"name": name, "features": features})
    return key_layers, per_layer, key_ids


def run_noise_anchor_check() -> CaseResult:
    res = CaseResult(
        "noise-expansion-metric-anchors",
        "Expanding irrelevant features leaves key grid bytes, duplicate counts and peaks anchored",
        "noise-and-metrics",
    )
    start = time.perf_counter()
    try:
        product = load_product()
    except Exception as exc:
        res.status = "ERROR"
        res.fail("product-import", Class.ENVIRONMENT, str(exc))
        return res

    try:
        base_layers = [twin_layer_payload(7, 700, with_repeats=True), twin_layer_payload(8, 800, with_repeats=True)]
        options = twin_per_layer_options()
        expected_layers = {le.name: le for le in twin_expectations(with_repeats=True)}

        base_bytes = product["encode"](base_layers, per_layer_options=options, default_options=None)
        # Repeated measurements of the SAME encoding must be byte-stable.
        repeat_bytes = [
            product["encode"](
                [twin_layer_payload(7, 700, with_repeats=True), twin_layer_payload(8, 800, with_repeats=True)],
                per_layer_options=options,
                default_options=None,
            )
            for _ in range(3)
        ]
        if any(b != base_bytes for b in repeat_bytes):
            res.fail("repeat-encode-byte-stability", Class.ARTIFACT_COORD,
                     "re-encoding the same key fixture produced different bytes",
                     actual=[hashlib.sha256(b).hexdigest()[:16] for b in [base_bytes] + repeat_bytes])
        else:
            res.info("repeat-encode-byte-stability", "4 independent encodes of the key tile are byte-identical")

        exp_layers, exp_options, key_ids = _build_expanded_layers()
        exp_bytes = product["encode"](exp_layers, per_layer_options=exp_options, default_options=None)

        base_tile = wire.parse_tile(base_bytes)
        exp_tile = wire.parse_tile(exp_bytes)

        metrics: Dict[str, Any] = {
            "total_tile_bytes_baseline": len(base_bytes),
            "total_tile_bytes_expanded": len(exp_bytes),
            "expansion_byte_delta": len(exp_bytes) - len(base_bytes),
            "layers_baseline": len(base_tile.layers),
            "layers_expanded": len(exp_tile.layers),
            "decoy_layers": 16,
            "decoy_features_per_layer": 48,
        }

        key_geom_bytes = 0
        expected_key_geom_bytes = 0
        base_counter: Counter = Counter()
        exp_key_counter: Counter = Counter()
        peaks_by_layer: Dict[str, int] = {}

        for name, key_id_set in key_ids.items():
            bl = base_tile.layer(name)
            el = exp_tile.layer(name)
            le = expected_layers[name]
            layer_peak = 0
            for fe in le.features:
                assert fe.feature_id is not None
                bf = bl.feature_by_id(fe.feature_id)
                ef = el.feature_by_id(fe.feature_id)
                if bf is None or ef is None:
                    res.fail("key-feature-presence:" + name, Class.ARTIFACT_COORD,
                             f"key feature {fe.feature_id} missing (base={bf is not None}, expanded={ef is not None})")
                    continue
                # The reference byte occupancy is the key geometry command payload
                # length, computed independently from the golden command words.
                golden_payload = wire.encode_geometry_command_stream(fe.command_words or [])
                expected_key_geom_bytes += len(golden_payload)
                key_geom_bytes += len(bf.geometry_raw)
                if bf.geometry_raw != golden_payload or ef.geometry_raw != golden_payload:
                    res.fail(
                        "key-geometry-byte-anchor:" + name + f":{fe.feature_id}",
                        Class.ARTIFACT_COORD,
                        "key geometry command bytes differ from the independently built golden",
                        expected=list(golden_payload),
                        actual={"base": list(bf.geometry_raw), "expanded": list(ef.geometry_raw)},
                    )
                if bf.geometry_raw != ef.geometry_raw:
                    res.fail(
                        "noise-does-not-touch-key-bytes:" + name + f":{fe.feature_id}",
                        Class.CONFIG_ATTRIBUTION,
                        "expanding unrelated features changed the key feature's serialized geometry bytes",
                        expected=hashlib.sha256(bf.geometry_raw).hexdigest(),
                        actual=hashlib.sha256(ef.geometry_raw).hexdigest(),
                    )
                if bf.geometry.vertices != fe.vertices or ef.geometry.vertices != fe.vertices:
                    res.fail(
                        "key-grid-anchor:" + name + f":{fe.feature_id}",
                        Class.ARTIFACT_COORD,
                        "key absolute grid points drifted in baseline or expanded tile",
                        expected=fe.vertices,
                        actual={"base": bf.geometry.vertices, "expanded": ef.geometry.vertices},
                    )
                for p in bf.geometry.vertices:
                    base_counter[p] += 1
                for p in ef.geometry.vertices:
                    exp_key_counter[p] += 1
                layer_peak = max(layer_peak, *(max(abs(x), abs(y)) for x, y in fe.vertices))
            peaks_by_layer[name] = layer_peak

        metrics["key_geometry_command_bytes"] = key_geom_bytes
        metrics["expected_key_geometry_command_bytes"] = expected_key_geom_bytes
        metrics["key_vertex_observations"] = sum(base_counter.values())
        metrics["peaks_by_key_layer"] = peaks_by_layer
        metrics["key_layer_count"] = len(key_ids)
        metrics["repeat_multiplicity_twin7_(4,5)"] = base_counter.get((4, 5), 0)
        metrics["repeat_multiplicity_twin8_(4,6)"] = base_counter.get((4, 6), 0)

        if key_geom_bytes != expected_key_geom_bytes:
            res.fail("byte-occupancy-anchor", Class.HARNESS_READER,
                     "measured key geometry byte occupancy != formula-derived reference",
                     expected=expected_key_geom_bytes, actual=key_geom_bytes)
        if base_counter != exp_key_counter:
            res.fail("duplicate-measurement-anchor", Class.ARTIFACT_COORD,
                     "key point multiplicity changed after noise expansion",
                     expected=dict(base_counter), actual=dict(exp_key_counter))
        if metrics["repeat_multiplicity_twin7_(4,5)"] != TWIN_REPEAT_COUNT:
            res.fail("repeat-measurement-count:twin7", Class.ARTIFACT_COORD,
                     f"the repeated key cell (4,5) must be measured {TWIN_REPEAT_COUNT} times",
                     expected=TWIN_REPEAT_COUNT, actual=metrics["repeat_multiplicity_twin7_(4,5)"])
        if metrics["repeat_multiplicity_twin8_(4,6)"] != TWIN_REPEAT_COUNT:
            res.fail("repeat-measurement-count:twin8", Class.ARTIFACT_COORD,
                     f"the repeated key cell (4,6) must be measured {TWIN_REPEAT_COUNT} times",
                     expected=TWIN_REPEAT_COUNT, actual=metrics["repeat_multiplicity_twin8_(4,6)"])
        if peaks_by_layer != {"twin7": 7, "twin8": 8}:
            res.fail("peak-anchor", Class.ARTIFACT_COORD,
                     "per-layer key peak coordinates must remain constrained by the key grid and layer count",
                     expected={"twin7": 7, "twin8": 8}, actual=peaks_by_layer)
        if len(exp_tile.layers) != 18:
            res.fail("expansion-layer-count", Class.ARTIFACT_COORD, "expanded tile must contain 2 key + 16 decoy layers",
                     expected=18, actual=len(exp_tile.layers))
        for li in range(16):
            dl = exp_tile.layer(f"noise_layer_{li:02d}")
            if len(dl.features) != 48:
                res.fail(f"decoy-feature-count:noise_layer_{li:02d}", Class.ARTIFACT_COORD,
                         "decoy layer should carry 48 irrelevant features", actual=len(dl.features))
        if metrics["expansion_byte_delta"] <= 0:
            res.fail("noise-byte-growth", Class.HARNESS_READER, "expanded tile should be strictly larger")

        # Tile-wide peak may be dominated by decoys; it is reported separately
        # and must never replace the key peak reference.
        tile_wide_peak = 0
        for layer in exp_tile.layers:
            for f in layer.features:
                for x, y in f.geometry.vertices:
                    tile_wide_peak = max(tile_wide_peak, abs(x), abs(y))
        metrics["tile_wide_peak_including_decoys"] = tile_wide_peak
        res.observations["metrics"] = metrics
        res.info(
            "noise-anchor-summary",
            f"key bytes={key_geom_bytes} (formula={expected_key_geom_bytes}), key observations="
            f"{metrics['key_vertex_observations']}, peaks={peaks_by_layer}, "
            f"tile {len(base_bytes)}B -> {len(exp_bytes)}B (+{metrics['expansion_byte_delta']}); "
            f"tile-wide peak with decoys={tile_wide_peak} (not used as key reference)",
        )
    except Exception as exc:  # noqa: BLE001
        res.status = "ERROR"
        import traceback

        res.fail("noise-check-execution", Class.HARNESS_READER, f"{type(exc).__name__}: {exc}",
                 evidence={"traceback": traceback.format_exc()[-1500:]})
    res.duration_ms = (time.perf_counter() - start) * 1000
    return res


# ---------------------------------------------------------------------------
# Special suite: the double-reflection / 7-vs-8 contrast that self-roundtrip
# checks cannot see
# ---------------------------------------------------------------------------

def run_reverse_contrast_check() -> CaseResult:
    res = CaseResult(
        "reverse-configuration-contrast",
        "Independent wire view vs reversed/legacy interpretation: half-grid sentinels and 7/8 grades",
        "diagnostic-contrast",
    )
    start = time.perf_counter()
    try:
        product = load_product()
        options = twin_per_layer_options()
        layers = [twin_layer_payload(8, 800)]  # eight half probes on extent-8 layer
        data = product["encode"](layers, per_layer_options=options, default_options=None)
        tile = wire.parse_tile(data)
        layer = tile.layer("twin8")
        by_id = {f.id: f for f in layer.features}
        actual_table = [(by_id[800 + k].geometry.vertices[0][0], by_id[800 + k].geometry.vertices[0][1]) for k in range(8)]

        correct_wire_y = [point[1] for point in TWIN_GOLDEN_8]
        half_even_snaps = [snap_half_even(y) for _x, y in TWIN_PROBES]
        legacy_seven = [snap_half_up(y) for y in LEGACY_HALF_UP_SEVEN]
        legacy_eight = [snap_half_up(y) for y in LEGACY_HALF_UP_EIGHT]
        reverse_rounding_y = [8 - snap_half_up(y) for _x, y in TWIN_PROBES]
        reverse_axis_y = half_even_snaps  # flip removed: wire y == snapped input y

        contrast = {
            "actual_independent_wire_table": actual_table,
            "correct_contract_table": list(TWIN_GOLDEN_8),
            "correct_contract_wire_y": correct_wire_y,
            "half_even_snapped_input_y": half_even_snaps,
            "legacy_half_up_seven_grades": legacy_seven,
            "legacy_half_up_eight_grades": legacy_eight,
            "reverse_rounding_wire_y": reverse_rounding_y,
            "reverse_axis_removed_flip_y": reverse_axis_y,
            "rounding_model_divergence_indices": [
                k for k in range(8) if reverse_rounding_y[k] != correct_wire_y[k]
            ],
            "axis_model_divergence_indices": [
                k for k in range(8) if reverse_axis_y[k] != correct_wire_y[k]
            ],
        }
        res.observations["contrast"] = contrast

        if actual_table != list(TWIN_GOLDEN_8):
            res.fail("actual-matches-correct-contract", Class.ARTIFACT_COORD,
                     "twin8 independent wire table differs from the pinned contract",
                     expected=list(TWIN_GOLDEN_8), actual=actual_table)

        if len(set(legacy_seven)) != 7 or legacy_seven != [1, 2, 3, 4, 5, 6, 7]:
            res.fail("legacy-seven-grade-table", Class.HARNESS_READER,
                     "the reversed/half-up seven-probe model must yield exactly grades 1..7",
                     expected=[1, 2, 3, 4, 5, 6, 7], actual=legacy_seven)
        if len(set(legacy_eight)) != 8 or legacy_eight != [1, 2, 3, 4, 5, 6, 7, 8]:
            res.fail("legacy-eight-grade-table", Class.HARNESS_READER,
                     "the reversed/half-up eight-probe model must yield exactly grades 1..8",
                     expected=list(range(1, 9)), actual=legacy_eight)
        if contrast["rounding_model_divergence_indices"] != [0, 2, 4, 6]:
            res.fail("half-grid-sentinel-indices", Class.HARNESS_READER,
                     "only the lower-even exact-half ties (0.5,2.5,4.5,6.5) expose a one-cell rounding reversal",
                     expected=[0, 2, 4, 6], actual=contrast["rounding_model_divergence_indices"])
        if contrast["axis_model_divergence_indices"] != [0, 1, 2, 5, 6, 7]:
            res.fail("axis-reflection-sentinel-indices", Class.HARNESS_READER,
                     "removing the Y reflection mirrors every probe except the two landing on mid-extent cell 4",
                     expected=[0, 1, 2, 5, 6, 7], actual=contrast["axis_model_divergence_indices"])

        # The old blind check: matched encode/decode round trip recovers the
        # snapped INPUT table and therefore cannot see the wire-axis question.
        decoded = product["decode"](data, per_layer_options={"twin8": {"y_coord_down": False}})
        dec_layer = decoded["twin8"]
        dec_y = []
        for k in range(8):
            f = next(f for f in dec_layer["features"] if f["id"] == 800 + k)
            dec_y.append(f["geometry"]["coordinates"][1])
        if dec_y != half_even_snaps:
            if actual_table == list(TWIN_GOLDEN_8):
                res.fail("roundtrip-blind-spot-witness", Class.READBACK_INTERPRETATION,
                         "independent wire is correct but matched-convention decode did not recover input snaps",
                         expected=half_even_snaps, actual=dec_y)
            else:
                res.info("roundtrip-blind-spot-witness",
                         "matched decode diverges under the injected/incorrect artifact grid; "
                         "the coordinate failure above is the root cause")
        res.info(
            "roundtrip-blind-spot",
            f"encode+matched-decode returns input snaps {dec_y} (identity); it cannot distinguish the "
            f"wire axis. The independent reader sees {correct_wire_y}; the reversed models diverge at "
            f"half-grid sentinels {contrast['rounding_model_divergence_indices']} (rounding) and "
            f"{contrast['axis_model_divergence_indices']} (axis).",
        )
    except Exception as exc:  # noqa: BLE001
        res.status = "ERROR"
        import traceback

        res.fail("contrast-execution", Class.HARNESS_READER, f"{type(exc).__name__}: {exc}",
                 evidence={"traceback": traceback.format_exc()[-1500:]})
    res.duration_ms = (time.perf_counter() - start) * 1000
    return res


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

def run_all(filter_substr: Optional[str] = None) -> List[CaseResult]:
    results: List[CaseResult] = []
    for scn in cases_mod.all_scenarios():
        if filter_substr and filter_substr not in scn.id:
            continue
        results.append(run_scenario(scn))
    specials = [
        run_isolation_check,
        run_noise_anchor_check,
        run_reverse_contrast_check,
        de280_scene.run_de280_publish_contract,
    ]
    for special in specials:
        result = special()
        if filter_substr and filter_substr not in result.case_id:
            continue
        results.append(result)
    return results
