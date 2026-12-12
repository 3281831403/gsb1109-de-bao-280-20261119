"""Independent MVT reading end.

Unlike :mod:`mapbox_vector_tile.decoder`, this module:

* parses the protobuf wire itself (:mod:`publishkit.wire`),
* decodes the command stream with its own delta/zig-zag walk,
* keeps **raw integer rings and their signed areas** (the decisive evidence
  for degeneration — a ring count alone cannot tell a collapsed hole from a
  real one), and
* never imports the library decoder.

It is used by the verification workbench to re-read published tiles and by the
Pillow renderer to rasterize what an independent client would see.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from publishkit.wire import (
    CMD_LINE_TO,
    CMD_MOVE_TO,
    CMD_SEG_END,
    GEOM_LINESTRING,
    GEOM_POINT,
    GEOM_POLYGON,
    RawTile,
    parse_tile_wire,
)


@dataclass(frozen=True)
class Ring:
    """One MVT ring in *stored* tile coordinates (Y axis as encoded).

    ``points`` are the decoded integer vertices in command order, without a
    repeated closing vertex.  ``area2`` is the twice-signed shoelace area of
    the implicitly closed ring; ``area2 == 0`` means the ring is a line/point
    on the integer grid.
    """

    points: tuple[tuple[int, int], ...]
    area2: int

    @property
    def zero_area(self) -> bool:
        return self.area2 == 0

    def closed_points(self) -> list[tuple[int, int]]:
        pts = list(self.points)
        if pts and pts[0] != pts[-1]:
            pts.append(pts[0])
        return pts


def signed_area2(points: list[tuple[int, int]] | tuple[tuple[int, int], ...]) -> int:
    total = 0
    n = len(points)
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        total += x1 * y2 - x2 * y1
    return total


@dataclass
class ReadFeature:
    source_index: int
    id: int | None
    type_code: int
    properties: dict[str, object]
    rings: list[Ring] = field(default_factory=list)
    points: list[tuple[int, int]] = field(default_factory=list)  # point/line coords
    command_count: int = 0

    @property
    def type_name(self) -> str:
        return {
            GEOM_POINT: "Point",
            GEOM_LINESTRING: "LineString",
            GEOM_POLYGON: "Polygon",
        }.get(self.type_code, f"Unknown({self.type_code})")

    @property
    def source_id(self) -> str | None:
        value = self.properties.get("source_id")
        return str(value) if value is not None else None


@dataclass
class ReadLayer:
    name: str
    extent: int
    version: int
    features: list[ReadFeature]


@dataclass
class ReadTile:
    path: str | None
    layers: list[ReadLayer]

    def layer(self, name: str = "survey") -> ReadLayer | None:
        for layer in self.layers:
            if layer.name == name:
                return layer
        return self.layers[0] if self.layers else None

    def feature_by_source_id(self, source_id: str, layer: str = "survey") -> ReadFeature | None:
        lyr = self.layer(layer)
        if lyr is None:
            return None
        for feature in lyr.features:
            if feature.source_id == source_id:
                return feature
        return None


def _decode_commands(geometry: list[int]) -> tuple[list[Ring], list[tuple[int, int]], int]:
    """Walk an MVT command array with an independent implementation.

    Returns ``(rings, flat_points, command_count)``.  For polygon features
    every ``SegEnd`` closes a ring; for line/point features the accumulated
    coordinates are returned in ``flat_points``.
    """
    rings: list[Ring] = []
    flat: list[tuple[int, int]] = []
    current: list[tuple[int, int]] = []
    dx = dy = 0
    i = 0
    command_count = 0

    def finish_ring() -> None:
        if not current:
            return
        rings.append(Ring(points=tuple(current), area2=signed_area2(current)))

    while i < len(geometry):
        raw_cmd = geometry[i]
        i += 1
        cmd = raw_cmd & 0x07
        length = raw_cmd >> 3
        command_count += 1

        if cmd == CMD_SEG_END:
            finish_ring()
            current = []
            continue

        if cmd in (CMD_MOVE_TO, CMD_LINE_TO):
            for _ in range(length):
                if i + 1 >= len(geometry):
                    raise ValueError("truncated coordinate pair in geometry command stream")
                zx = geometry[i]
                zy = geometry[i + 1]
                i += 2
                x = (zx >> 1) ^ -(zx & 1)
                y = (zy >> 1) ^ -(zy & 1)
                dx += x
                dy += y
                point = (dx, dy)
                flat.append(point)
                # A MoveTo that starts a new sub-path after an unterminated
                # ring closes the previous one (defensive; our encoder always
                # emits SegEnd).
                if cmd == CMD_MOVE_TO and current and cmd is not None:
                    finish_ring()
                    current = []
                current.append(point)
        else:
            raise ValueError(f"unknown MVT command id {cmd} at geometry offset {i - 1}")

    if current:
        # Trailing coordinates without SegEnd: for polygons treat as a ring,
        # for lines the caller uses ``flat``.
        finish_ring()
    return rings, flat, command_count


def read_tile_bytes(data: bytes, path: str | None = None) -> ReadTile:
    raw: RawTile = parse_tile_wire(data)
    layers: list[ReadLayer] = []
    for raw_layer in raw.layers:
        values = [rv.value for rv in raw_layer.values]
        features: list[ReadFeature] = []
        for index, rf in enumerate(raw_layer.features):
            props: dict[str, object] = {}
            tags = rf.tags
            if len(tags) % 2 != 0:
                raise ValueError(f"layer {raw_layer.name!r} feature {index}: odd tag count")
            for key_idx, val_idx in zip(tags[0::2], tags[1::2]):
                if key_idx >= len(raw_layer.keys) or val_idx >= len(values):
                    raise ValueError(f"layer {raw_layer.name!r} feature {index}: tag index out of range")
                props[raw_layer.keys[key_idx]] = values[val_idx]
            rings, flat, cmd_count = _decode_commands(rf.geometry)
            features.append(
                ReadFeature(
                    source_index=index,
                    id=rf.id,
                    type_code=rf.type,
                    properties=props,
                    rings=rings,
                    points=flat,
                    command_count=cmd_count,
                )
            )
        layers.append(
            ReadLayer(
                name=raw_layer.name,
                extent=raw_layer.extent or 4096,
                version=raw_layer.version,
                features=features,
            )
        )
    return ReadTile(path=path, layers=layers)


def read_tile_file(path: str | Path) -> ReadTile:
    p = Path(path)
    return read_tile_bytes(p.read_bytes(), path=str(p))


def normalize_ring_to_canonical(ring: Ring, *, extent: int, y_axis: str) -> tuple[tuple[int, int], ...]:
    """Map stored ring coordinates back to the canonical Y-up tile plane.

    ``y_axis`` is the orientation the tile was *encoded* with and the reader
    should assume:

    * ``"yup"``  – standard MVT path: encoder flipped Y (``stored = E - v``);
                   canonical Y-up local coordinate is ``v = E - stored_y``.
    * ``"ydown"`` – no-flip path: stored Y is already screen/Y-down local;
                   canonical Y-up is ``v = E - stored_y`` as well.

    Both conventions therefore normalize with the same reflection once the
    matching encode/decode convention is used.
    """
    if y_axis not in ("yup", "ydown"):
        raise ValueError(f"unknown y_axis {y_axis!r}")
    return tuple((x, extent - y) for x, y in ring.points)


def ring_in_global_plane(
    ring: Ring, *, tile_x: int, tile_y: int, extent: int, y_axis: str, y_tile_rows: int
) -> tuple[tuple[int, int], ...]:
    """Normalize a ring into the shared global Y-up grid used by the planner.

    ``tile_y`` is the slippy/screen row (0 = top) and ``y_tile_rows`` is the
    number of tile rows at this zoom (``2 ** z`` for the square sample world).
    The global grid origin is the world's bottom-left; each tile is ``extent``
    grid units wide/high.
    """
    local = normalize_ring_to_canonical(ring, extent=extent, y_axis=y_axis)
    y_up_row = y_tile_rows - 1 - tile_y
    return tuple((x + tile_x * extent, y + y_up_row * extent) for x, y in local)
