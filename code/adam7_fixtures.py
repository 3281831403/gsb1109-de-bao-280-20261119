"""
Deterministic Adam7 PNG fixtures and arrival/corruption helpers used by
``test_adam7_stream.py`` and ``adam7_preview_demo.py``.

Everything here is stdlib-only and builds real, spec-valid Adam7 PNGs with
selectable per-row PNG filters, chunk splitting, truncation, CRC damage and
large trailing ancillary payloads.  The independent oracle is PyPNG's
``png.Reader`` (used by the tests/demo), not this encoder.
"""

from __future__ import annotations

import os
import random
import struct
import zlib
from typing import Callable, Optional, Sequence

from adam7_stream import ADAM7, PNG_SIGNATURE, build_pass_specs  # noqa: F401

CODE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(CODE_DIR)
ARTIFACT_DIR = os.path.join(REPO_ROOT, "artifacts", "adam7_preview")

# color type -> channel count
CT_PLANES = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


# ---------------------------------------------------------------------------
# Deterministic sample images
# ---------------------------------------------------------------------------

def pattern_samples(width: int, height: int, planes: int, bitdepth: int,
                     seed: int = 1) -> list[int]:
    """A deterministic, edge-rich native-sample image (flat pixel order)."""
    maxv = (1 << bitdepth) - 1
    out: list[int] = []
    for y in range(height):
        for x in range(width):
            for c in range(planes):
                if bitdepth == 16:
                    v = (x * 4099 + y * 97 + c * 7919 + seed * 131) & 0xFFFF
                    # force a few exact extremes
                    if (x + y + c + seed) % 97 == 0:
                        v = 0
                    elif (x * 3 + y + c + seed) % 89 == 0:
                        v = 0xFFFF
                else:
                    v = (x * 7 + y * 13 + c * 29 + seed * 5) & maxv
                    if (x + y + c + seed) % 11 == 0:
                        v = 0
                    elif (x + c + seed) % 13 == 0:
                        v = maxv
                out.append(v)
    return out


def make_palette(entries: int = 16, seed: int = 7) -> bytes:
    rnd = random.Random(seed)
    return b"".join(bytes((rnd.randrange(256), rnd.randrange(256),
                           rnd.randrange(256))) for _ in range(entries))


def make_trns(entries: int, seed: int = 11) -> bytes:
    rnd = random.Random(seed)
    return bytes(rnd.randrange(200, 256) for _ in range(entries))


# ---------------------------------------------------------------------------
# Packing + forward filters (the exact inverse of adam7_stream.undo_filter)
# ---------------------------------------------------------------------------

def pack_unfiltered_row(values: Sequence[int], pixel_count: int,
                        bitdepth: int, planes: int) -> bytes:
    if bitdepth == 8:
        return bytes(int(v) & 0xFF for v in values[:pixel_count * planes])
    if bitdepth == 16:
        return struct.pack("!%dH" % (pixel_count * planes),
                           *[int(v) & 0xFFFF for v in values[:pixel_count * planes]])
    # sub-byte, planes == 1
    spb = 8 // bitdepth
    mask = (1 << bitdepth) - 1
    vals = list(values[:pixel_count])
    padded = vals + [0] * ((-len(vals)) % spb)
    out = bytearray()
    for i in range(0, len(padded), spb):
        byte = 0
        for k, v in enumerate(padded[i:i + spb]):
            shift = bitdepth * (spb - 1 - k)
            byte |= (int(v) & mask) << shift
        out.append(byte)
    return bytes(out)


def apply_forward_filter(ftype: int, raw: bytes, previous: Optional[bytes],
                         fu: int) -> bytes:
    n = len(raw)
    if ftype == 0:
        return bytes(raw)
    if previous is None:
        previous = b"\x00" * n
    out = bytearray(n)
    if ftype == 1:  # Sub
        for i in range(n):
            a = raw[i - fu] if i >= fu else 0
            out[i] = (raw[i] - a) & 0xFF
    elif ftype == 2:  # Up
        for i in range(n):
            out[i] = (raw[i] - previous[i]) & 0xFF
    elif ftype == 3:  # Average
        for i in range(n):
            a = raw[i - fu] if i >= fu else 0
            out[i] = (raw[i] - ((a + previous[i]) >> 1)) & 0xFF
    elif ftype == 4:  # Paeth
        for i in range(n):
            a = raw[i - fu] if i >= fu else 0
            c = previous[i - fu] if i >= fu else 0
            b = previous[i]
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
            out[i] = (raw[i] - pr) & 0xFF
    else:
        raise ValueError("bad filter type %r" % ftype)
    return bytes(out)


def default_filter_choice(global_row: int, pass_index: int,
                           row_in_pass: int) -> int:
    """Cycle through all five filters so every reversal path is exercised."""
    return global_row % 5


# ---------------------------------------------------------------------------
# PNG assembly
# ---------------------------------------------------------------------------

def png_chunk(tag: bytes, data: bytes, crc_override: Optional[int] = None) -> bytes:
    out = struct.pack("!I", len(data)) + tag + data
    crc = zlib.crc32(tag)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    if crc_override is not None:
        crc = crc_override & 0xFFFFFFFF
    return out + struct.pack("!I", crc)


def encode_adam7(width: Optional[int] = None, height: Optional[int] = None,
                  samples: Optional[Sequence[int]] = None,
                  planes: Optional[int] = None,
                  bitdepth: int = 8,
                  color_type: Optional[int] = None,
                  seed: int = 1,
                  filter_choice: Optional[Callable[[int, int, int], int]] = None,
                  palette: Optional[bytes] = None,
                  trns: Optional[bytes] = None,
                  idat_split: int = 1,
                  compress_level: int = 9,
                  w: Optional[int] = None,
                  h: Optional[int] = None) -> bytes:
    """Encode a real Adam7 PNG from deterministic or supplied samples.

    ``w``/``h`` are accepted as aliases for ``width``/``height`` so scenario
    tables can use the short keys.
    """
    if width is None:
        width = w
    if height is None:
        height = h
    assert width is not None and height is not None
    if color_type is None:
        # channel count -> PNG colour type for the non-palette families:
        # 1 plane -> greyscale(0), 2 -> LA(4), 3 -> RGB(2), 4 -> RGBA(6).
        color_type = {1: 0, 2: 4, 3: 2, 4: 6}.get(planes, 2)
    if planes is None:
        planes = CT_PLANES[color_type]
    if color_type == 3 and palette is None:
        palette = make_palette(1 << bitdepth, seed=seed)
    if samples is None:
        samples = pattern_samples(width, height, planes, bitdepth, seed)
    if filter_choice is None:
        filter_choice = default_filter_choice

    specs = build_pass_specs(width, height)
    filtered_stream = bytearray()
    global_row = 0
    for spec in specs:
        p = spec["pass_index"]
        prev_raw: Optional[bytes] = None
        row_in_pass = 0
        for y in spec["ys"]:
            x0, dx = spec["x0"], spec["dx"]
            ppr = (width - x0 + dx - 1) // dx if x0 < width else 0
            row_vals: list[int] = []
            for i in range(ppr):
                fx = x0 + i * dx
                base = (y * width + fx) * planes
                row_vals.extend(samples[base + c] for c in range(planes))
            raw_row = pack_unfiltered_row(row_vals, ppr, bitdepth, planes)
            fu = max(1, (bitdepth * planes) // 8)
            ft = int(filter_choice(global_row, p, row_in_pass)) & 0x07
            if ft > 4:
                ft = 0
            filtered = apply_forward_filter(ft, raw_row, prev_raw, fu)
            filtered_stream.append(ft)
            filtered_stream.extend(filtered)
            prev_raw = raw_row
            global_row += 1
            row_in_pass += 1

    compressed = zlib.compress(bytes(filtered_stream), compress_level)

    ihdr = struct.pack("!2I5B", width, height, bitdepth, color_type,
                       0, 0, 1)  # compression/filter/adam7
    parts = [PNG_SIGNATURE, png_chunk(b"IHDR", ihdr)]
    if palette is not None:
        parts.append(png_chunk(b"PLTE", palette))
    if trns is not None:
        parts.append(png_chunk(b"tRNS", trns))

    # Split the single zlib byte stream across several IDAT chunks at
    # arbitrary offsets (legal: IDAT payloads concatenate).
    if idat_split <= 1:
        idat_parts = [compressed]
    else:
        cut = len(compressed) // idat_split
        idat_parts = [compressed[i * cut:(i + 1) * cut]
                      for i in range(idat_split - 1)]
        idat_parts.append(compressed[(idat_split - 1) * cut:])
        idat_parts = [p for p in idat_parts if p]
    for payload in idat_parts:
        parts.append(png_chunk(b"IDAT", payload))
    parts.append(png_chunk(b"IEND", b""))
    return b"".join(parts)


# ---------------------------------------------------------------------------
# Chunk inspection / mutations / arrival rhythms
# ---------------------------------------------------------------------------

def iter_chunk_spans(data: bytes):
    """Yield dicts describing each PNG chunk (no CRC verification)."""
    assert data[:8] == PNG_SIGNATURE
    pos = 8
    idx = -1
    while pos + 8 <= len(data):
        length = struct.unpack("!I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        data_off = pos + 8
        crc_off = data_off + length
        end = crc_off + 4
        idx += 1
        yield {
            "index": idx, "type": ctype.decode("ascii", "replace"),
            "length": length, "hdr_off": pos, "data_off": data_off,
            "crc_off": crc_off, "end": end,
            "crc": struct.unpack("!I", data[crc_off:end])[0]
                  if end <= len(data) else None,
        }
        pos = end
        if ctype == b"IEND":
            break


def corrupt_chunk_crc(data: bytes, target: str = "last_idat",
                      xor: int = 0xFF) -> tuple[bytes, dict]:
    """Flip one byte of the CRC of the selected chunk (data stays intact)."""
    spans = list(iter_chunk_spans(data))
    if target == "last_idat":
        chosen = [s for s in spans if s["type"] == "IDAT"][-1]
    elif target == "iend":
        chosen = [s for s in spans if s["type"] == "IEND"][0]
    elif target == "last":
        chosen = spans[-1]
    elif isinstance(target, int):
        chosen = spans[target]
    else:
        raise ValueError(target)
    out = bytearray(data)
    flip_pos = chosen["crc_off"] + 3  # last CRC byte
    out[flip_pos] ^= xor
    info = {k: chosen[k] for k in ("index", "type", "length", "crc_off")}
    info["flipped_offset"] = flip_pos
    info["original_crc"] = chosen["crc"]
    return bytes(out), info


def corrupt_chunk_data_byte(data: bytes, target: str = "last_idat",
                             offset_in_data: int = 0, xor: int = 0x01
                             ) -> tuple[bytes, dict]:
    """Flip a data byte in a chunk WITHOUT repairing its CRC (CRC then fails)."""
    spans = list(iter_chunk_spans(data))
    chosen = [s for s in spans if s["type"] == "IDAT"][-1] if target == "last_idat" \
        else spans[-1]
    pos = chosen["data_off"] + offset_in_data
    out = bytearray(data)
    out[pos] ^= xor
    return bytes(out), {"index": chosen["index"], "type": chosen["type"],
                        "flipped_offset": pos}


def truncate_bytes(data: bytes, offset: int) -> bytes:
    return data[:max(0, min(len(data), offset))]


def add_large_text_tail(data: bytes, payload_size: int,
                        keyword: bytes = b"Comment") -> bytes:
    """Insert a big tEXt ancillary chunk immediately before IEND.

    The bytes up to (and including) the IDAT stream are unchanged, so the
    prefix needed for the first Adam7 pixels is identical across tail sizes.
    """
    spans = list(iter_chunk_spans(data))
    iend = [s for s in spans if s["type"] == "IEND"][0]
    text_data = keyword + b"\x00" + (b"Q" * payload_size)
    chunk = png_chunk(b"tEXt", text_data)
    return data[:iend["hdr_off"]] + chunk + data[iend["hdr_off"]:]


def slice_rhythm(data: bytes, sizes: Sequence[int],
                  seed: int = 0) -> list[bytes]:
    """Slice ``data`` into chunks whose sizes cycle through ``sizes``."""
    chunks: list[bytes] = []
    pos = 0
    i = 0
    rnd = random.Random(seed)
    while pos < len(data):
        n = sizes[i % len(sizes)]
        if isinstance(n, tuple):  # (min,max) random range
            n = rnd.randrange(n[0], n[1] + 1)
        chunks.append(data[pos:pos + n])
        pos += n
        i += 1
    return chunks


def chunk_boundary_rhythm(data: bytes, split_inside: bool = False) -> list[bytes]:
    """One block per PNG chunk (optionally also split header/data/crc)."""
    chunks: list[bytes] = []
    pos = 0
    for s in iter_chunk_spans(data):
        if split_inside:
            chunks.append(data[pos:s["data_off"]])          # len+type header
            chunks.append(data[s["data_off"]:s["crc_off"]])  # data
            chunks.append(data[s["crc_off"]:s["end"]])      # crc
        else:
            chunks.append(data[pos:s["end"]])
        pos = s["end"]
    if pos < len(data):
        chunks.append(data[pos:])
    return [c for c in chunks if c]


def find_cut_for_partial_pass(data: bytes, decoder_factory=None) -> tuple[int, dict]:
    """Find a file offset whose truncation state matches the brief's case:
    at least one Adam7 pass is fully delivered while a later pass is missing
    its final row(s) (``0 < confirmed < total``, verdict truncated).

    Scans candidate offsets from early to late and returns the first cut with
    that shape; a broader sweep is used only if the fractions miss.
    """
    from adam7_stream import PreviewDecoder

    def probe(off: int):
        dec = PreviewDecoder()
        dec.feed(data[:off])
        rep = dec.finish()
        return dec, rep

    fractions = (0.25, 0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65,
                 0.70, 0.75, 0.80, 0.85, 0.90, 0.93, 0.95, 0.97, 0.985)
    best = None
    for f in fractions:
        off = int(len(data) * f)
        dec, rep = probe(off)
        if rep.verdict != "truncated":
            continue
        if not (0 < rep.confirmed_pixels < rep.total_pixels):
            continue
        complete = [ps for ps in rep.pass_status if ps["complete"]]
        partial = [ps for ps in rep.pass_status
                   if 0 < ps["rows_done"] < ps["rows_total"]]
        if not complete:
            continue
        score = (len(complete), len(partial), rep.confirmed_pixels)
        candidate = (off, rep, complete, partial)
        if partial:
            # Prefer a cut that lands inside a pass (its tail is missing).
            return off, _cut_info(off, len(data), rep)
        if best is None or score > best[0]:
            best = (score, candidate)
    if best is not None:
        off, rep, _, _ = best[1]
        return off, _cut_info(off, len(data), rep)

    # Fine sweep over every chunk-boundary-ish offset (cheap for fixtures).
    for off in range(8, len(data)):
        dec, rep = probe(off)
        if (rep.verdict == "truncated" and 0 < rep.confirmed_pixels < rep.total_pixels
                and any(ps["complete"] for ps in rep.pass_status)):
            return off, _cut_info(off, len(data), rep)
    raise RuntimeError("could not find a useful truncation offset")


def _cut_info(off: int, total_len: int, rep) -> dict:
    return {
        "confirmed": rep.confirmed_pixels,
        "total": rep.total_pixels,
        "pass_status": rep.pass_status,
        "offset_fraction": round(off / total_len, 4),
        "reason": rep.reason,
    }
