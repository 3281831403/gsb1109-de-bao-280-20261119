"""Tests for the publish workbench: independent reader, dual-Y reconciliation,
the short-sample fate table, interleaved reload and incremental scope."""

from pathlib import Path

from shapely.geometry import Polygon

from mapbox_vector_tile import encode
from mapbox_vector_tile.Mapbox import vector_tile_pb2 as pb2
from publishkit.grid import TileRef, TileScheme
from publishkit.independent_reader import read_tile_bytes
from publishkit.model import SourceDataset, SourceFeature, SourceRing
from publishkit.publisher import TilePublisher
from publishkit.verify import run_verification
from publishkit.wire import parse_tile_wire


def _tiny_dataset() -> SourceDataset:
    # 4x4 lattice of 6-unit faces over [-24,24]^2, zoom 1 (4 tiles, span 24).
    features = []
    for i in range(4):
        for j in range(4):
            x = -24 + i * 6
            y = -24 + j * 6
            ring = ((x, y), (x + 6, y), (x + 6, y + 6), (x, y + 6))
            features.append(
                SourceFeature(
                    source_id=f"face-{i}-{j}",
                    kind="face",
                    rings=[SourceRing(ring_id=f"face-{i}-{j}:outer", points=ring)],
                )
            )
    return SourceDataset(name="tiny", bounds=(-24.0, -24.0, 24.0, 24.0), features=features)


def test_wire_reader_matches_protobuf_schema_on_encoded_tile():
    pbf = encode(
        {
            "name": "survey",
            "features": [
                {"geometry": Polygon([(0, 0), (10, 0), (10, 10), (0, 10)], [[(2, 2), (3, 2), (3, 3), (2, 3)]])}
            ],
        },
        default_options={"extents": 4096},
    )
    raw = parse_tile_wire(pbf)
    pb_tile = pb2.tile()
    pb_tile.ParseFromString(pbf)
    assert len(raw.layers) == len(pb_tile.layers) == 1
    rl, pl = raw.layers[0], pb_tile.layers[0]
    assert rl.name == pl.name and rl.extent == pl.extent
    assert len(rl.features) == len(pl.features) == 1
    rf, pf = rl.features[0], pl.features[0]
    assert rf.type == pf.type == 3
    assert rf.geometry == list(pf.geometry)
    reader = read_tile_bytes(pbf)
    feature = reader.layer("survey").features[0]
    assert len(feature.rings) == 2  # exterior + hole
    assert all(not ring.zero_area for ring in feature.rings)


def test_end_to_end_verification_short_scene_passes(tmp_path: Path):
    report = run_verification(tmp_path / "mvt280", run_incremental=False)
    assert report["all_passed"] is True, [c for c in report["checks"] if not c["passed"]]
    ids = {c["id"] for c in report["checks"]}
    assert {
        "cli_entry",
        "independent_wire_reader",
        "dual_y_same_plane",
        "topology_fate_table",
        "horizontal_edge_exact",
        "seam_continuity_pixels",
        "seam_detector_selftest",
        "overlap_and_blank_reconciliation",
        "interleaved_generation_reload",
        "adjacent_zoom_levels",
        "legacy_baseline_contrast",
    } <= ids
    assert (tmp_path / "mvt280" / "verification_report.json").exists()
    assert (tmp_path / "mvt280" / "renders" / "seam_fixed_z1.png").exists()
    assert (tmp_path / "mvt280" / "source" / "short_sample.geojson").exists()


def test_incremental_republish_scope_and_unchanged_tiles(tmp_path: Path):
    ds_v1 = _tiny_dataset()
    out = tmp_path / "store_root"
    pub = TilePublisher(ds_v1, out)
    scheme = pub.scheme(zoom=1, extent=256, overlap_source=0.25)
    manifest = pub.publish_matrix([(1, 256)], ["yup"], store_name="store", order="sequential", overlap_source=0.25)
    assert manifest["tile_count"] == 4

    def hashes():
        store = out / "store" / "yup"
        return {str(p.relative_to(store)): p.read_bytes() for p in store.rglob("*.pbf")}

    before = hashes()
    # Refine the interior face (i=1,j=1 -> bounds [-18,-12]^2) into 4 subfaces.
    ds_v2 = SourceDataset(
        name="tiny",
        bounds=ds_v1.bounds,
        features=[f for f in ds_v1.features if f.source_id != "face-1-1"]
        + [
            SourceFeature(
                source_id=f"face-1-1-sub{d}{e}",
                kind="face-refined",
                rings=[
                    SourceRing(
                        ring_id=f"face-1-1-sub{d}{e}:outer",
                        points=(
                            (-18 + d * 3, -18 + e * 3),
                            (-15 + d * 3, -18 + e * 3),
                            (-15 + d * 3, -15 + e * 3),
                            (-18 + d * 3, -15 + e * 3),
                        ),
                    )
                ],
            )
            for d in range(2)
            for e in range(2)
        ],
    )
    changed_bounds = (-18.0, -18.0, -12.0, -12.0)
    expected = scheme.tiles_intersecting_bounds(changed_bounds, overlap_source=0.25)
    # The face sits inside the bottom-left slippy tile (x=0, y=1) and the
    # small pad cannot reach a neighbouring tile.
    assert expected == [TileRef(1, 0, 1)]
    pub2 = TilePublisher(ds_v2, out)
    records = pub2.republish_refs(ds_v2, scheme, expected, orientation="yup", store_name="store")
    assert len(records) == 1
    after = hashes()
    changed = [rel for rel, data in after.items() if before[rel] != data]
    assert changed == ["1/0/1.pbf"]
    for rel, data in after.items():
        if rel != "1/0/1.pbf":
            assert data == before[rel]


def test_scheme_shared_seam_maps_to_edge_and_zero_local_row():
    scheme = TileScheme(-64, -64, 64, 64, zoom=1, extent=256, overlap_source=0.5)
    left = TileRef(1, 0, 1)
    right = TileRef(1, 1, 1)
    # Seam point X=0, Y=-16 (Y-up) -> global (256, 192).
    gx, gy = scheme.to_global(0.0, -16.0)
    assert (round(gx), round(gy)) == (256, 192)
    assert scheme.global_to_local_yup(gx, gy, left) == (256, 192)  # left sees extent edge
    assert scheme.global_to_local_yup(gx, gy, right) == (0, 192)  # right sees origin
