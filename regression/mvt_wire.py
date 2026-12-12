"""Independent Mapbox Vector Tile (MVT) protobuf wire reader/writer.

This module is deliberately written from the MVT protobuf wire contract
(https://github.com/mapbox/vector-tile-spec/blob/master/2.1/vector_tile.proto)
using only the Python standard library.  It does **not** import
``mapbox_vector_tile.decoder`` or the shipped ``vector_tile_pb2`` generated
module, so a regression built on it can re-interpret the *actual serialized
artifact* through a separate read port instead of trusting the encoder/decoder
round trip (whose two Y reflections cancel).

The reader keeps the raw payload bytes of every top-level layer and every
feature/geometry field so that byte-level attribution checks are possible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

# MVT geometry command ids (3 low bits of the command word).
CMD_MOVE_TO = 1
CMD_LINE_TO = 2
CMD_SEG_END = 7

# MVT feature geometry type enum.
GEOM_UNKNOWN = 0
GEOM_POINT = 1
GEOM_LINESTRING = 2
GEOM_POLYGON = 3

# Proto field numbers from vector_tile.proto.
F_TILE_LAYERS = 3
F_LAYER_VERSION = 15
F_LAYER_NAME = 1
F_LAYER_FEATURES = 2
F_LAYER_KEYS = 3
F_LAYER_VALUES = 4
F_LAYER_EXTENT = 5
F_FEATURE_ID = 1
F_FEATURE_TAGS = 2
F_FEATURE_TYPE = 3
F_FEATURE_GEOMETRY = 4
F_VALUE_STRING = 1
F_VALUE_FLOAT = 2
F_VALUE_DOUBLE = 3
F_VALUE_INT = 4
F_VALUE_UINT = 5
F_VALUE_SINT = 6
F_VALUE_BOOL = 7


class WireError(ValueError):
    """Raised when the artifact cannot be interpreted by this read port."""

    def __init__(self, message: str, offset: Optional[int] = None):
        super().__init__(message if offset is None else f"{message} (byte offset {offset})")
        self.offset = offset


# ---------------------------------------------------------------------------
# Low-level varint / zigzag
# ---------------------------------------------------------------------------

def read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    """Read an unsigned LEB128 varint at ``pos``. Returns ``(value, new_pos)``."""
    result = 0
    shift = 0
    n = len(buf)
    while True:
        if pos >= n or shift > 70:
            raise WireError("truncated or over-long varint", offset=pos)
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7


def write_varint(value: int) -> bytes:
    """Encode a non-negative integer as an unsigned LEB128 varint."""
    if value < 0:
        raise ValueError("write_varint only accepts non-negative integers")
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def zigzag_decode(value: int) -> int:
    """Decode a sint32/sint64 zig-zag unsigned varint to a signed integer."""
    return (value >> 1) ^ -(value & 1)


def zigzag_encode(value: int) -> int:
    """Encode a signed integer to its zig-zag unsigned representation."""
    return (value << 1) ^ (value >> 31)


def tag(field_number: int, wire_type: int) -> bytes:
    return write_varint((field_number << 3) | wire_type)


def len_delimited(field_number: int, payload: bytes) -> bytes:
    return tag(field_number, 2) + write_varint(len(payload)) + payload


def varint_field(field_number: int, value: int) -> bytes:
    return tag(field_number, 0) + write_varint(value)


# ---------------------------------------------------------------------------
# Geometry command stream
# ---------------------------------------------------------------------------

@dataclass
class CommandTrace:
    """One MVT geometry command and the vertices it produced."""

    cmd: int
    length: int
    deltas: List[Tuple[int, int]] = field(default_factory=list)
    points: List[Tuple[int, int]] = field(default_factory=list)

    @property
    def name(self) -> str:
        return {CMD_MOVE_TO: "MoveTo", CMD_LINE_TO: "LineTo", CMD_SEG_END: "ClosePath"}.get(
            self.cmd, f"Unknown({self.cmd})"
        )


@dataclass
class Path:
    """A single MoveTo-started sub-path with its absolute integer vertices."""

    move: Tuple[int, int]
    vertices: List[Tuple[int, int]]  # includes the move vertex
    closed: bool = False

    @property
    def has_zero_step(self) -> bool:
        return any(self.vertices[i] == self.vertices[i - 1] for i in range(1, len(self.vertices)))


@dataclass
class GeometryDecode:
    commands: List[CommandTrace]
    paths: List[Path]
    vertices: List[Tuple[int, int]]  # every parameter pair in stream order
    words: List[int] = field(default_factory=list)  # decoded varint command stream

    @property
    def absolute_points(self) -> List[Tuple[int, int]]:
        return list(self.vertices)

    def duplicate_point_counts(self) -> Dict[Tuple[int, int], int]:
        counts: Dict[Tuple[int, int], int] = {}
        for point in self.vertices:
            counts[point] = counts.get(point, 0) + 1
        return counts


def decode_geometry(geometry_bytes: bytes) -> GeometryDecode:
    """Decode a packed ``feature.geometry`` payload into absolute grid vertices.

    The absolute cursor starts at ``(0, 0)`` exactly as the MVT spec mandates;
    every MoveTo/LineTo parameter pair is a zig-zag delta from the previous
    cursor position.
    """
    words: List[int] = []
    pos = 0
    while pos < len(geometry_bytes):
        word, pos = read_varint(geometry_bytes, pos)
        words.append(word)

    commands: List[CommandTrace] = []
    paths: List[Path] = []
    vertices: List[Tuple[int, int]] = []
    cursor_x = cursor_y = 0
    current_path: Optional[Path] = None
    k = 0
    while k < len(words):
        word = words[k]
        k += 1
        cmd = word & 0x07
        length = word >> 3
        trace = CommandTrace(cmd=cmd, length=length)

        if cmd == CMD_SEG_END:
            if length != 1:
                raise WireError(f"ClosePath command has repeat count {length}, expected 1")
            trace.cmd = CMD_SEG_END
            commands.append(trace)
            if current_path is not None:
                current_path.closed = True
                current_path = None
            continue

        if cmd not in (CMD_MOVE_TO, CMD_LINE_TO):
            raise WireError(f"unknown geometry command id {cmd} in word {word}")

        for _ in range(length):
            if k + 1 >= len(words):
                raise WireError(
                    f"command {trace.name} length {length} runs past end of geometry stream"
                )
            dx = zigzag_decode(words[k])
            dy = zigzag_decode(words[k + 1])
            k += 2
            cursor_x += dx
            cursor_y += dy
            point = (cursor_x, cursor_y)
            trace.deltas.append((dx, dy))
            trace.points.append(point)
            vertices.append(point)

            if cmd == CMD_MOVE_TO:
                # A MoveTo may carry several pairs (MultiPoint encoding); each
                # pair starts a fresh path in the decoded vertex model.
                current_path = Path(move=point, vertices=[point])
                paths.append(current_path)
            else:  # CMD_LINE_TO
                if current_path is None:
                    # Tolerate a LineTo without a preceding MoveTo by opening a
                    # path at the cursor origin rather than dropping the point.
                    current_path = Path(move=(0, 0), vertices=[])
                    paths.append(current_path)
                current_path.vertices.append(point)

        commands.append(trace)

    return GeometryDecode(
        commands=commands, paths=paths, vertices=vertices, words=words
    )


def encode_geometry_command_stream(command_words: Sequence[int]) -> bytes:
    """Serialize an already-assembled sequence of geometry command varints."""
    return b"".join(write_varint(word) for word in command_words)


# ---------------------------------------------------------------------------
# Generic protobuf field walking
# ---------------------------------------------------------------------------

@dataclass
class RawField:
    field: int
    wire_type: int
    varint: Optional[int] = None
    payload: Optional[bytes] = None
    fixed64: Optional[bytes] = None
    fixed32: Optional[bytes] = None


def iter_fields(buf: bytes) -> List[RawField]:
    """Walk a protobuf message into raw fields (one entry per tag)."""
    fields: List[RawField] = []
    pos = 0
    n = len(buf)
    while pos < n:
        tag_value, pos = read_varint(buf, pos)
        field_no = tag_value >> 3
        wire_type = tag_value & 0x07
        if field_no == 0:
            raise WireError("illegal field number 0")
        if wire_type == 0:
            value, pos = read_varint(buf, pos)
            fields.append(RawField(field_no, wire_type, varint=value))
        elif wire_type == 2:
            length, pos = read_varint(buf, pos)
            if pos + length > n:
                raise WireError(f"length-delimited field {field_no} truncated")
            payload = buf[pos : pos + length]
            pos += length
            fields.append(RawField(field_no, wire_type, payload=payload))
        elif wire_type == 1:
            if pos + 8 > n:
                raise WireError(f"fixed64 field {field_no} truncated")
            fields.append(RawField(field_no, wire_type, fixed64=buf[pos : pos + 8]))
            pos += 8
        elif wire_type == 5:
            if pos + 4 > n:
                raise WireError(f"fixed32 field {field_no} truncated")
            fields.append(RawField(field_no, wire_type, fixed32=buf[pos : pos + 4]))
            pos += 4
        elif wire_type in (3, 4):
            raise WireError(f"deprecated proto group wire type {wire_type} is not supported")
        else:
            raise WireError(f"unsupported wire type {wire_type} for field {field_no}")
    return fields


def _decode_value(payload: bytes) -> Tuple[str, object]:
    """Decode a vector_tile.tile.value message to ``(kind, python_value)``."""
    for rf in iter_fields(payload):
        if rf.field == F_VALUE_STRING and rf.wire_type == 2:
            return "string", rf.payload.decode("utf-8")
        if rf.field == F_VALUE_BOOL and rf.wire_type == 0:
            return "bool", bool(rf.varint)
        if rf.field == F_VALUE_INT and rf.wire_type == 0:
            return "int", rf.varint  # int64 is varint (two's complement only for negatives via sint)
        if rf.field == F_VALUE_UINT and rf.wire_type == 0:
            return "uint", rf.varint
        if rf.field == F_VALUE_SINT and rf.wire_type == 0:
            return "sint", zigzag_decode(rf.varint)
        if rf.field == F_VALUE_DOUBLE and rf.wire_type == 1 and rf.fixed64 is not None:
            import struct

            return "double", struct.unpack("<d", rf.fixed64)[0]
        if rf.field == F_VALUE_FLOAT and rf.wire_type == 5 and rf.fixed32 is not None:
            import struct

            return "float", struct.unpack("<f", rf.fixed32)[0]
    return "unknown", None


# ---------------------------------------------------------------------------
# Tile / layer / feature model
# ---------------------------------------------------------------------------

@dataclass
class WireFeature:
    raw: bytes
    id: Optional[int]
    type: int
    tags: List[int]
    geometry_raw: bytes
    geometry: GeometryDecode
    properties: Dict[str, object] = field(default_factory=dict)
    property_entries: List[Tuple[str, object]] = field(default_factory=list)


@dataclass
class WireLayer:
    raw: bytes
    name: str
    version: Optional[int]
    extent: int
    keys: List[str]
    values: List[Tuple[str, object]]
    features: List[WireFeature]

    def feature_by_id(self, feature_id: int) -> Optional[WireFeature]:
        for feature in self.features:
            if feature.id == feature_id:
                return feature
        return None

    def feature_by_marker(self, key: str, value: object) -> Optional[WireFeature]:
        for feature in self.features:
            if feature.properties.get(key) == value:
                return feature
        return None


@dataclass
class WireTile:
    raw: bytes
    layers: List[WireLayer]

    def layer(self, name: str) -> WireLayer:
        for layer in self.layers:
            if layer.name == name:
                return layer
        raise KeyError(f"layer {name!r} not present in artifact; have {[l.name for l in self.layers]}")

    def has_layer(self, name: str) -> bool:
        return any(layer.name == name for layer in self.layers)


def _parse_feature(payload: bytes, keys: Sequence[str], values: Sequence[Tuple[str, object]]) -> WireFeature:
    feature_id: Optional[int] = None
    ftype = GEOM_UNKNOWN
    tags: List[int] = []
    geometry_raw = b""
    for rf in iter_fields(payload):
        if rf.field == F_FEATURE_ID and rf.wire_type == 0:
            feature_id = rf.varint
        elif rf.field == F_FEATURE_TAGS and rf.wire_type == 2 and rf.payload is not None:
            # packed repeated uint32: payload is a varint stream.
            pos = 0
            while pos < len(rf.payload):
                value, pos = read_varint(rf.payload, pos)
                tags.append(value)
        elif rf.field == F_FEATURE_TYPE and rf.wire_type == 0:
            ftype = rf.varint if rf.varint is not None else GEOM_UNKNOWN
        elif rf.field == F_FEATURE_GEOMETRY and rf.wire_type == 2 and rf.payload is not None:
            # Repeated uint32 with packed=true -> one length-delimited payload
            # containing the concatenated command varints.  If an encoder ever
            # emits unpacked geometry fields, only the last would survive here;
            # the shipped encoder always packs, and the cross-check catches it.
            geometry_raw = rf.payload

    if len(tags) % 2 != 0:
        raise WireError(f"feature id={feature_id} has odd number of tags ({len(tags)})")

    properties: Dict[str, object] = {}
    entries: List[Tuple[str, object]] = []
    for key_idx, val_idx in zip(tags[0::2], tags[1::2]):
        if key_idx >= len(keys):
            raise WireError(f"tag key index {key_idx} out of range (keys={len(keys)})")
        if val_idx >= len(values):
            raise WireError(f"tag value index {val_idx} out of range (values={len(values)})")
        key = keys[key_idx]
        kind, value = values[val_idx]
        properties[key] = value
        entries.append((key, value))

    geometry = decode_geometry(geometry_raw) if geometry_raw else GeometryDecode([], [], [])
    return WireFeature(
        raw=payload,
        id=feature_id,
        type=ftype,
        tags=tags,
        geometry_raw=geometry_raw,
        geometry=geometry,
        properties=properties,
        property_entries=entries,
    )


def parse_tile(data: bytes) -> WireTile:
    """Parse a serialized MVT tile with the independent read port."""
    if not isinstance(data, (bytes, bytearray)):
        raise WireError("tile artifact must be bytes")
    data = bytes(data)
    layers: List[WireLayer] = []
    for rf in iter_fields(data):
        if rf.field != F_TILE_LAYERS or rf.wire_type != 2 or rf.payload is None:
            continue
        layer_payload = rf.payload
        name = ""
        version: Optional[int] = None
        extent = 4096  # proto default
        keys: List[str] = []
        values: List[Tuple[str, object]] = []
        feature_payloads: List[bytes] = []

        for lf in iter_fields(layer_payload):
            if lf.field == F_LAYER_NAME and lf.wire_type == 2 and lf.payload is not None:
                name = lf.payload.decode("utf-8")
            elif lf.field == F_LAYER_VERSION and lf.wire_type == 0:
                version = lf.varint
            elif lf.field == F_LAYER_EXTENT and lf.wire_type == 0:
                extent = lf.varint if lf.varint is not None else extent
            elif lf.field == F_LAYER_KEYS and lf.wire_type == 2 and lf.payload is not None:
                keys.append(lf.payload.decode("utf-8"))
            elif lf.field == F_LAYER_VALUES and lf.wire_type == 2 and lf.payload is not None:
                values.append(_decode_value(lf.payload))
            elif lf.field == F_LAYER_FEATURES and lf.wire_type == 2 and lf.payload is not None:
                feature_payloads.append(lf.payload)

        features = [_parse_feature(fp, keys, values) for fp in feature_payloads]
        layers.append(
            WireLayer(
                raw=layer_payload,
                name=name,
                version=version,
                extent=extent,
                keys=keys,
                values=values,
                features=features,
            )
        )
    return WireTile(raw=data, layers=layers)


# ---------------------------------------------------------------------------
# Minimal artifact writer (used for hand-crafted read-port fixtures)
# ---------------------------------------------------------------------------

class TileBuilder:
    """Build valid MVT bytes with the same wire contract, independently."""

    def __init__(self) -> None:
        self.layers: List[bytes] = []

    def add_layer(
        self,
        name: str,
        features: Sequence[bytes],
        extent: int = 4096,
        version: int = 2,
        keys: Sequence[str] = (),
        values: Sequence[bytes] = (),
    ) -> "TileBuilder":
        body = b""
        body += len_delimited(F_LAYER_NAME, name.encode("utf-8"))
        body += varint_field(F_LAYER_VERSION, version)
        body += varint_field(F_LAYER_EXTENT, extent)
        for key in keys:
            body += len_delimited(F_LAYER_KEYS, key.encode("utf-8"))
        for value_msg in values:
            body += len_delimited(F_LAYER_VALUES, value_msg)
        for feature in features:
            body += len_delimited(F_LAYER_FEATURES, feature)
        self.layers.append(body)
        return self

    def serialize(self) -> bytes:
        return b"".join(len_delimited(F_TILE_LAYERS, layer) for layer in self.layers)


def build_feature(
    geometry_words: Sequence[int],
    ftype: int = GEOM_LINESTRING,
    feature_id: Optional[int] = None,
    tags: Sequence[int] = (),
) -> bytes:
    body = b""
    if feature_id is not None:
        body += varint_field(F_FEATURE_ID, feature_id)
    if tags:
        packed = b"".join(write_varint(t) for t in tags)
        body += len_delimited(F_FEATURE_TAGS, packed)
    body += varint_field(F_FEATURE_TYPE, ftype)
    body += len_delimited(F_FEATURE_GEOMETRY, encode_geometry_command_stream(geometry_words))
    return body


def point_command(x: int, y: int) -> List[int]:
    """MoveTo(1) with absolute grid coordinates (deltas from origin)."""
    return [
        (1 << 3) | CMD_MOVE_TO,
        zigzag_encode(x),
        zigzag_encode(y),
    ]


def move_command(dx: int, dy: int) -> List[int]:
    return [(1 << 3) | CMD_MOVE_TO, zigzag_encode(dx), zigzag_encode(dy)]


def line_command(deltas: Sequence[Tuple[int, int]]) -> List[int]:
    """LineTo(len(deltas)) followed by zig-zag deltas."""
    words = [(len(deltas) << 3) | CMD_LINE_TO]
    for dx, dy in deltas:
        words.append(zigzag_encode(dx))
        words.append(zigzag_encode(dy))
    return words


def close_command() -> List[int]:
    return [(1 << 3) | CMD_SEG_END]


def string_value(message: str) -> bytes:
    return len_delimited(F_VALUE_STRING, message.encode("utf-8"))


def bool_value(value: bool) -> bytes:
    return varint_field(F_VALUE_BOOL, 1 if value else 0)
