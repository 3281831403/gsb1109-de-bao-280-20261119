"""Minimal, dependency-free protobuf-wire reader for Mapbox Vector Tiles.

This module is intentionally independent of ``mapbox_vector_tile.decoder`` and of
the generated ``vector_tile_pb2`` module: it parses the raw protobuf wire
format of the MVT ``tile`` message directly.  It exists so the publish
workbench has a genuinely separate reading end for item-by-item review.

Only the subset of the MVT schema used by the publisher is modelled:

    tile   { repeated Layer layers = 3; }
    Layer  { string name = 1; repeated Feature features = 2;
             repeated string keys = 3; repeated Value values = 4;
             uint32 extent = 5 [default 4096]; uint32 version = 15; }
    Feature{ uint64 id = 1; repeated uint32 tags = 2 [packed];
             GeomType type = 3; repeated uint32 geometry = 4 [packed]; }
    Value  { string string_value = 1; float float_value = 2;
             double double_value = 3; int64 int_value = 4;
             uint64 uint_value = 5; sint64 sint_value = 6; bool bool_value = 7; }
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any, Iterator

# MVT geometry command / type constants (from vector_tile.proto).
CMD_MOVE_TO = 1
CMD_LINE_TO = 2
CMD_SEG_END = 7

GEOM_UNKNOWN = 0
GEOM_POINT = 1
GEOM_LINESTRING = 2
GEOM_POLYGON = 3

_WIRE_VARINT = 0
_WIRE_FIXED64 = 1
_WIRE_LENGTH = 2
_WIRE_FIXED32 = 5


class WireError(ValueError):
    """Raised when a tile payload cannot be parsed as an MVT protobuf message."""


def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise WireError("truncated varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 63:
            raise WireError("varint too long")


def _read_fields(buf: bytes) -> Iterator[tuple[int, int, Any]]:
    """Yield ``(field_number, wire_type, value)`` for every top-level field.

    Varint values are ints; length-delimited values are ``bytes``; fixed32/64
    values are raw ``bytes`` of width 4/8.
    """
    pos = 0
    while pos < len(buf):
        tag, pos = read_varint(buf, pos)
        field_no = tag >> 3
        wire_type = tag & 0x07
        if field_no == 0:
            raise WireError(f"invalid field number 0 at offset {pos}")
        if wire_type == _WIRE_VARINT:
            value, pos = read_varint(buf, pos)
        elif wire_type == _WIRE_LENGTH:
            length, pos = read_varint(buf, pos)
            if pos + length > len(buf):
                raise WireError("truncated length-delimited field")
            value = buf[pos : pos + length]
            pos += length
        elif wire_type == _WIRE_FIXED64:
            if pos + 8 > len(buf):
                raise WireError("truncated fixed64")
            value = buf[pos : pos + 8]
            pos += 8
        elif wire_type == _WIRE_FIXED32:
            if pos + 4 > len(buf):
                raise WireError("truncated fixed32")
            value = buf[pos : pos + 4]
            pos += 4
        else:
            raise WireError(f"unsupported wire type {wire_type} for field {field_no}")
        yield field_no, wire_type, value


def _parse_packed_varints(payload: bytes) -> list[int]:
    out: list[int] = []
    pos = 0
    while pos < len(payload):
        value, pos = read_varint(payload, pos)
        out.append(value)
    return out


def _zigzag_decode(n: int) -> int:
    return (n >> 1) ^ -(n & 1)


@dataclass
class RawValue:
    kind: str
    value: Any


def parse_value(payload: bytes) -> RawValue:
    for field_no, wire_type, value in _read_fields(payload):
        if field_no == 1 and wire_type == _WIRE_LENGTH:
            return RawValue("string", value.decode("utf-8"))
        if field_no == 2 and wire_type == _WIRE_FIXED32:
            return RawValue("float", struct.unpack("<f", value)[0])
        if field_no == 3 and wire_type == _WIRE_FIXED64:
            return RawValue("double", struct.unpack("<d", value)[0])
        if field_no == 4 and wire_type == _WIRE_VARINT:
            # int64 is two's-complement 64 bit on the wire.
            return RawValue("int", value - (1 << 64) if value >= (1 << 63) else value)
        if field_no == 5 and wire_type == _WIRE_VARINT:
            return RawValue("uint", value)
        if field_no == 6 and wire_type == _WIRE_VARINT:
            return RawValue("sint", _zigzag_decode(value))
        if field_no == 7 and wire_type == _WIRE_VARINT:
            return RawValue("bool", bool(value))
    return RawValue("unset", None)


@dataclass
class RawFeature:
    id: int | None = None
    tags: list[int] = field(default_factory=list)
    type: int = GEOM_UNKNOWN
    geometry: list[int] = field(default_factory=list)


@dataclass
class RawLayer:
    name: str = ""
    extent: int = 4096
    version: int = 1
    keys: list[str] = field(default_factory=list)
    values: list[RawValue] = field(default_factory=list)
    features: list[RawFeature] = field(default_factory=list)


@dataclass
class RawTile:
    layers: list[RawLayer] = field(default_factory=list)


def parse_tile_wire(data: bytes) -> RawTile:
    """Parse an MVT tile payload with the standalone wire reader."""
    tile = RawTile()
    for field_no, wire_type, value in _read_fields(data):
        if field_no != 3 or wire_type != _WIRE_LENGTH:
            # The schema only has repeated Layer at field 3; ignore unknowns
            # and any non-layer fields gracefully.
            continue
        layer = RawLayer()
        for lf_no, lf_wire, lf_value in _read_fields(value):
            if lf_no == 1 and lf_wire == _WIRE_LENGTH:
                layer.name = lf_value.decode("utf-8")
            elif lf_no == 2 and lf_wire == _WIRE_LENGTH:
                layer.features.append(_parse_feature(lf_value))
            elif lf_no == 3 and lf_wire == _WIRE_LENGTH:
                layer.keys.append(lf_value.decode("utf-8"))
            elif lf_no == 4 and lf_wire == _WIRE_LENGTH:
                layer.values.append(parse_value(lf_value))
            elif lf_no == 5 and lf_wire == _WIRE_VARINT:
                layer.extent = int(lf_value)
            elif lf_no == 15 and lf_wire == _WIRE_VARINT:
                layer.version = int(lf_value)
        tile.layers.append(layer)
    return tile


def _parse_feature(payload: bytes) -> RawFeature:
    feature = RawFeature()
    for field_no, wire_type, value in _read_fields(payload):
        if field_no == 1 and wire_type == _WIRE_VARINT:
            feature.id = int(value)
        elif field_no == 2:  # tags (packed or repeated varint)
            if wire_type == _WIRE_LENGTH:
                feature.tags.extend(_parse_packed_varints(value))
            elif wire_type == _WIRE_VARINT:
                feature.tags.append(int(value))
        elif field_no == 3 and wire_type == _WIRE_VARINT:
            feature.type = int(value)
        elif field_no == 4:  # geometry commands (packed or repeated varint)
            if wire_type == _WIRE_LENGTH:
                feature.geometry.extend(_parse_packed_varints(value))
            elif wire_type == _WIRE_VARINT:
                feature.geometry.append(int(value))
    return feature
