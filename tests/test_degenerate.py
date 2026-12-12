"""Tests for integer-grid degeneration handling in the encoder."""

from shapely.geometry import Polygon

from mapbox_vector_tile import encode
from mapbox_vector_tile.degenerate import drop_degenerate_polygon_parts, ring_area2
from mapbox_vector_tile.Mapbox import vector_tile_pb2 as pb2
from mapbox_vector_tile.utils import POLYGON
from publishkit.independent_reader import read_tile_bytes


def _features(pbf):
    tile = pb2.tile()
    tile.ParseFromString(pbf)
    return [(layer, feature) for layer in tile.layers for feature in layer.features]


def test_ring_area2_distinguishes_line_from_polygon():
    assert ring_area2([(0, 0), (10, 0), (10, 4), (0, 4)]) == 80
    assert ring_area2([(8, -24), (16, -24), (16, -24), (8, -24)]) == 0


def test_zero_area_exterior_is_removed_as_whole_item():
    degenerate = Polygon([(8, -24), (16, -24), (16, -24), (8, -24)])
    assert drop_degenerate_polygon_parts(degenerate) is None


def test_collapsed_inner_ring_dropped_but_exterior_kept():
    coast = Polygon(
        [(-48, -40), (48, -40), (48, -8), (16, -8), (16, -16), (-16, -16), (-16, -8), (-48, -8)],
        [[(-3.05, -19.5), (-2.95, -19.5), (-2.95, -17.5), (-3.05, -17.5)]],
    )
    cleaned = drop_degenerate_polygon_parts(coast)
    assert cleaned is not None
    assert cleaned.geom_type == "Polygon"
    assert len(cleaned.interiors) == 0  # the 0.1-wide lake collapses on the 256 grid? see below


def test_tiny_hole_survives_when_grid_keeps_area():
    # At extents=4096 with raw coordinates the hole is far from the grid collapse.
    wide_hole = [[100, 100], [120, 100], [120, 120], [100, 120]]
    poly = Polygon([(0, 0), (400, 0), (400, 400), (0, 400)], [wide_hole])
    cleaned = drop_degenerate_polygon_parts(poly)
    assert len(cleaned.interiors) == 1


def test_encode_default_drops_zero_area_polygon_feature():
    island = Polygon([(8, -24), (16, -24), (16, -24), (8, -24)])
    pbf = encode(
        {"name": "survey", "features": [{"geometry": island, "properties": {"source_id": "island-zero"}}]},
        default_options={"extents": 256},
    )
    assert _features(pbf) == []


def test_encode_legacy_option_keeps_degenerate_feature():
    island = Polygon([(8, -24), (16, -24), (16, -24), (8, -24)])
    pbf = encode(
        {"name": "survey", "features": [{"geometry": island, "properties": {"source_id": "island-zero"}}]},
        default_options={"extents": 256, "drop_degenerate_polygons": False},
    )
    layers_features = _features(pbf)
    assert len(layers_features) == 1
    layer, feature = layers_features[0]
    # The raw stream still carries a POLYGON feature whose ring is a line.
    assert feature.type == POLYGON
    reader_feature = read_tile_bytes(pbf).layer("survey").features[0]
    assert len(reader_feature.rings) == 1
    assert reader_feature.rings[0].zero_area


def test_encode_drops_collapsed_hole_ring_from_stream():
    # Coordinates chosen so the narrow hole snaps to one column at extent 256.
    coast = Polygon(
        [(0, 0), (256, 0), (256, 256), (0, 256)],
        [[[120.0, 100.0], [120.2, 100.0], [120.2, 120.0], [120.0, 120.0]]],
    )
    pbf = encode(
        {"name": "survey", "features": [{"geometry": coast, "properties": {}}]},
        default_options={"extents": 256},
    )
    layers_features = _features(pbf)
    assert len(layers_features) == 1
    _, feature = layers_features[0]
    assert feature.type == POLYGON
    # Proper command-walking read: only the exterior ring survives.
    reader_feature = read_tile_bytes(pbf).layer("survey").features[0]
    assert len(reader_feature.rings) == 1
    assert not reader_feature.rings[0].zero_area
