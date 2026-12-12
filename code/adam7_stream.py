"""
Streaming, receipt-driven Adam7 (PNG interlace method 1) preview decoder.

This module is deliberately self-contained (Python standard library only) so
that it can be imported from a test, a demo script, or a generated verifier
without configuring the rest of PyPNG.  It implements the *delivery* semantics
required by progressive/partial downloads:

* bytes are consumed through a chunk framing state machine that can pause
  inside a chunk header, chunk data, or a CRC;
* IDAT payload bytes are fed straight into a streaming ``zlib`` decompressor
  -- the whole IDAT chunk (and all later chunks) never has to be buffered;
* decompressed Adam7 scanlines are reversed (all five PNG filters) the moment
  a complete reduced scanline is available, and each one is delivered as a
  :class:`ScanlineReceipt` carrying the *real* full-image coordinates and the
  original per-pass pixel counts;
* delivered pixels are append-only: a later truncation or a later chunk CRC
  failure never removes pixels that were already confirmed;
* :class:`FinalReport` distinguishes "all pixels decoded" from "the whole
  container/integrity chain actually closed" (clean zlib Adler end, every
  chunk CRC, IEND).  A canvas that is already full is never reported as
  verified unless that terminal point is really reached.

Two input styles are supported:

Push (arrival rhythms / explicit pauses / resumes)::

    dec = PreviewDecoder()
    for block in arrival_blocks:          # arbitrary boundaries
        receipts = dec.feed(block)        # 0..n ScanlineReceipt
    report = dec.finish()                  # FinalReport

Pull (lazy reads with real byte accounting)::

    reader = CountingReader(path)
    result = run_stream(reader, chunk_size=512, stop_after_first_pixels=True)
    result.receipts[0].pixels ...          # first deliverable sample
    result.reader.bytes_read               # only the prefix actually pulled

The reference oracle used by the bundled tests is PyPNG's own
``png.Reader(...).read()`` on the *complete* original file; every confirmed
coordinate here is compared against that decode.
"""

from __future__ import annotations

import io
import json
import math
import os
import struct
import zlib
from array import array
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional, Sequence

__version__ = "1.0.0"

__all__ = [
    "ADAM7",
    "PassRow",
    "ChunkInfo",
    "CrcError",
    "ScanlineReceipt",
    "FinalReport",
    "PreviewDecoder",
    "CountingReader",
    "StreamResult",
    "PreviewStream",
    "build_pass_specs",
    "build_schedule",
    "undo_filter",
    "unpack_samples",
    "write_rgba_png",
    "decode_bytes",
    "decode_file",
    "run_stream",
    "iter_receipts",
    "deliver_first_pixels",
    "main",
]


PNG_SIGNATURE = bytes((137, 80, 78, 71, 13, 10, 26, 10))

#: (xstart, ystart, xstep, ystep) for the seven Adam7 passes.
#: Mirrors ``png.adam7`` in the parent package; kept local so this module is
#: importable on its own.
ADAM7: tuple[tuple[int, int, int, int], ...] = (
    (0, 0, 8, 8),   # pass 1: every 8th column/row, top-left block
    (4, 0, 8, 8),   # pass 2
    (0, 4, 4, 8),   # pass 3
    (2, 0, 4, 4),   # pass 4
    (0, 2, 2, 4),   # pass 5
    (1, 0, 2, 2),   # pass 6
    (0, 1, 1, 2),   # pass 7 (full resolution)
)

COLOR_TYPE_CHANNELS = {
    0: 1,   # greyscale
    2: 3,   # RGB
    3: 1,   # indexed / palette
    4: 2,   # greyscale + alpha
    6: 4,   # RGBA
}

VALID_BIT_DEPTHS = (1, 2, 4, 8, 16)


class Adam7StreamError(Exception):
    """Base class for streaming preview errors."""


class Adam7FormatError(Adam7StreamError):
    """The byte stream violates the PNG/Adam7 format in a hard way."""


@dataclass(frozen=True)
class PassRow:
    """One reduced Adam7 scanline in the order it appears in IDAT data."""

    pass_index: int          # 0..6
    pass_no: int             # 1..7 (human facing)
    x0: int                  # pass x start
    y0: int                  # pass y start
    dx: int                  # pass x step
    dy: int                  # pass y step
    y: int                   # full-image row coordinate of this scanline
    x_start: int             # first full-image x coordinate (== x0)
    x_step: int               # stride between pixels in this row
    pixel_count: int         # original number of pixels in this reduced row
    row_bytes: int           # packed filtered-data length (excl. filter byte)
    filter_unit: int         # PNG filter unit in bytes (>= 1)


@dataclass
class ChunkInfo:
    index: int
    type: str
    length: int
    offset: int              # absolute offset of the chunk's length/type header
    crc_ok: bool
    expected_crc: int
    actual_crc: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "type": self.type,
            "length": self.length,
            "offset": self.offset,
            "crc_ok": self.crc_ok,
            "expected_crc": "0x%08X" % self.expected_crc,
            "actual_crc": "0x%08X" % self.actual_crc,
        }


@dataclass
class CrcError:
    chunk_index: int
    type: str
    offset: int
    expected_crc: int
    actual_crc: int

    def to_dict(self) -> dict[str, Any]:
        d = ChunkInfo(
            self.chunk_index, self.type, 0, self.offset, False,
            self.expected_crc, self.actual_crc,
        ).to_dict()
        return d


@dataclass
class ScanlineReceipt:
    """A batch of newly confirmed original pixels from one Adam7 scanline."""

    seq: int
    pass_no: int
    pass_index: int
    geometry: dict[str, int]
    y: int
    x_start: int
    x_step: int
    pixel_count: int
    #: Each item is ``[x, y, channel0, ...]`` at the *original* sample
    #: values (native bit depth; palette images carry palette indices).
    pixels: list[list[int]]
    cumulative_pixels: int
    pass_status: list[dict[str, Any]]
    unknown: list[dict[str, Any]]
    integrity: dict[str, Any]
    bytes_received: int
    kind: str = "scanline"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "seq": self.seq,
            "pass": self.pass_no,
            "pass_index": self.pass_index,
            "geometry": dict(self.geometry),
            "y": self.y,
            "x_start": self.x_start,
            "x_step": self.x_step,
            "pixel_count": self.pixel_count,
            "pixels": self.pixels,
            "cumulative_pixels": self.cumulative_pixels,
            "pass_status": self.pass_status,
            "unknown": self.unknown,
            "integrity": self.integrity,
            "bytes_received": self.bytes_received,
            "verification_ended": False,
            "verdict": None,
        }

    def format_line(self) -> str:
        g = self.geometry
        return (
            f"#{self.seq:04d} pass{self.pass_no} "
            f"({g['x0']},{g['y0']}+{g['dx']},{g['dy']}) "
            f"row y={self.y} x={self.x_start} step={self.x_step} "
            f"pixels=+{self.pixel_count} total={self.cumulative_pixels}"
        )


@dataclass
class FinalReport:
    """Terminal receipt: the exact point where whole-image checking ends."""

    verdict: str             # verified | crc_error | truncated | decode_error
    verified: bool
    complete_pixels: bool
    width: int
    height: int
    bitdepth: int
    color_type: int
    planes: int
    interlace: int
    total_pixels: int
    confirmed_pixels: int
    missing_pixels: int
    scanline_receipts: int
    chunks_seen: int
    crc_errors: list[CrcError]
    zlib_clean: bool
    iend_seen: bool
    transport_state: str
    bytes_received: int
    reason: str
    pass_status: list[dict[str, Any]] = field(default_factory=list)
    unknown: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    kind: str = "final"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "verification_ended": True,
            "verdict": self.verdict,
            "verified": self.verified,
            "complete_pixels": self.complete_pixels,
            "width": self.width,
            "height": self.height,
            "bitdepth": self.bitdepth,
            "color_type": self.color_type,
            "planes": self.planes,
            "interlace": self.interlace,
            "total_pixels": self.total_pixels,
            "confirmed_pixels": self.confirmed_pixels,
            "missing_pixels": self.missing_pixels,
            "scanline_receipts": self.scanline_receipts,
            "chunks_seen": self.chunks_seen,
            "crc_errors": [e.to_dict() for e in self.crc_errors],
            "zlib_clean": self.zlib_clean,
            "iend_seen": self.iend_seen,
            "transport_state": self.transport_state,
            "bytes_received": self.bytes_received,
            "reason": self.reason,
            "pass_status": self.pass_status,
            "unknown": self.unknown,
            "events": self.events,
        }

    def format_line(self) -> str:
        flag = "VERIFIED" if self.verified else self.verdict.upper()
        return (
            f"FINAL {flag}: {self.confirmed_pixels}/{self.total_pixels} pixels "
            f"({self.scanline_receipts} rows), chunks={self.chunks_seen}, "
            f"crc_errors={len(self.crc_errors)}, zlib_clean={self.zlib_clean}, "
            f"iend={self.iend_seen} :: {self.reason}"
        )


# ---------------------------------------------------------------------------
# Adam7 geometry
# ---------------------------------------------------------------------------

def build_pass_specs(width: int, height: int) -> list[dict[str, Any]]:
    """Per-pass nominal geometry and the full ordered list of row y coords."""
    specs: list[dict[str, Any]] = []
    for p, (x0, y0, dx, dy) in enumerate(ADAM7):
        if x0 >= width:
            ys: list[int] = []
            nominal = 0
        else:
            ys = list(range(y0, height, dy))
            ppr = (width - x0 + dx - 1) // dx
            nominal = ppr * len(ys)
        specs.append({
            "pass_index": p,
            "pass_no": p + 1,
            "x0": x0,
            "y0": y0,
            "dx": dx,
            "dy": dy,
            "ys": ys,
            "nominal_pixels": nominal,
            "rows_total": len(ys),
        })
    return specs


def build_schedule(width: int, height: int, bitdepth: int,
                   planes: int) -> list[PassRow]:
    """Ordered reduced scanlines exactly as they appear in the IDAT stream."""
    schedule: list[PassRow] = []
    fu = max(1, (bitdepth * planes) // 8)
    for spec in build_pass_specs(width, height):
        x0, dx = spec["x0"], spec["dx"]
        for y in spec["ys"]:
            if x0 >= width:
                ppr = 0
            else:
                ppr = (width - x0 + dx - 1) // dx
            row_bytes = (bitdepth * planes * ppr + 7) // 8
            schedule.append(PassRow(
                pass_index=spec["pass_index"],
                pass_no=spec["pass_no"],
                x0=x0, y0=spec["y0"], dx=dx, dy=spec["dy"],
                y=y, x_start=x0, x_step=dx,
                pixel_count=ppr, row_bytes=row_bytes, filter_unit=fu,
            ))
    return schedule


# ---------------------------------------------------------------------------
# PNG filter reversal (byte exact with code/png.py)
# ---------------------------------------------------------------------------

def undo_filter(filter_type: int, scanline: bytes,
                previous: Optional[bytearray],
                filter_unit: int) -> bytearray:
    """Reverse one PNG row filter.

    ``scanline`` excludes the filter-type byte.  ``previous`` is the
    reconstructed preceding reduced row (``None`` at a pass start, in which
    case PNG treats it as all zero bytes).
    """
    n = len(scanline)
    if filter_type == 0:
        return bytearray(scanline)
    if filter_type not in (1, 2, 3, 4):
        raise Adam7FormatError("Invalid PNG filter type %d" % filter_type)
    if previous is None:
        previous = bytearray(n)
    src = bytes(scanline)
    out = bytearray(scanline)
    fu = max(1, filter_unit)

    if filter_type == 1:  # Sub
        for i in range(fu, n):
            out[i] = (src[i] + out[i - fu]) & 0xFF
    elif filter_type == 2:  # Up
        for i in range(n):
            out[i] = (src[i] + previous[i]) & 0xFF
    elif filter_type == 3:  # Average
        for i in range(n):
            a = out[i - fu] if i >= fu else 0
            out[i] = (src[i] + ((a + previous[i]) >> 1)) & 0xFF
    else:  # Paeth
        for i in range(n):
            a = out[i - fu] if i >= fu else 0
            c = previous[i - fu] if i >= fu else 0
            b = previous[i]
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            if pa <= pb and pa <= pc:
                pr = a
            elif pb <= pc:
                pr = b
            else:
                pr = c
            out[i] = (src[i] + pr) & 0xFF
    return out


def unpack_samples(row: bytes, pixel_count: int, bitdepth: int,
                   planes: int) -> Sequence[int]:
    """Unpack a reconstructed packed row into per-channel sample values.

    Matches ``png.Reader._bytes_to_values`` ordering (native bit depth;
    big-endian for 16-bit).
    """
    if bitdepth == 8:
        return bytearray(row)
    if bitdepth == 16:
        return array("H", struct.unpack("!%dH" % (len(row) // 2), row))
    # Sub-byte depths are only legal for greyscale or paletted images,
    # i.e. planes == 1.
    spb = 8 // bitdepth
    mask = (1 << bitdepth) - 1
    shifts = [bitdepth * i for i in reversed(range(spb))]
    out = bytearray()
    for byte in row:
        for shift in shifts:
            out.append((byte >> shift) & mask)
    return out[:pixel_count * planes]


def native_to_8(value: int, bitdepth: int) -> int:
    if bitdepth == 8:
        return value & 0xFF
    if bitdepth == 16:
        return (value * 255 + 32767) // 65535
    maximum = (1 << bitdepth) - 1
    return (value * 255 + maximum // 2) // maximum if maximum else 0


# ---------------------------------------------------------------------------
# Counting pull source
# ---------------------------------------------------------------------------

class CountingReader:
    """Wrap a path / file-like / bytes source and count real ``read`` bytes."""

    def __init__(self, source: Any):
        self.bytes_read = 0
        self.read_calls = 0
        self.max_read_size = 0
        self._owns = False
        if isinstance(source, (str, os.PathLike)):
            self._file = open(os.fspath(source), "rb")
            self._owns = True
        elif isinstance(source, (bytes, bytearray, memoryview)):
            self._file = io.BytesIO(bytes(source))
            self._owns = True
        elif hasattr(source, "read"):
            self._file = source
        else:
            raise TypeError("CountingReader expects path, bytes or a read() object")

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self._file.read()
        else:
            chunk = self._file.read(int(size))
        if chunk is None:
            chunk = b""
        self.read_calls += 1
        self.bytes_read += len(chunk)
        if size and size > 0:
            self.max_read_size = max(self.max_read_size, int(size))
        return chunk

    def close(self) -> None:
        if self._owns:
            try:
                self._file.close()
            except Exception:
                pass

    def __enter__(self) -> "CountingReader":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# The decoder
# ---------------------------------------------------------------------------

class PreviewDecoder:
    """Incremental Adam7 preview decoder with append-only pixel receipts."""

    def __init__(self) -> None:
        # Transport / bookkeeping
        self.buf = bytearray()
        self.tstate = "sig"          # sig | hdr | data | crc | done
        self.consumed = 0
        self.bytes_received = 0
        self.chunk_index = -1
        self.chunks: list[ChunkInfo] = []
        self.crc_errors: list[CrcError] = []
        self.events: list[dict[str, Any]] = []
        self._cur: Optional[dict[str, Any]] = None

        # IHDR / image geometry (filled when IHDR completes)
        self.width = 0
        self.height = 0
        self.bitdepth = 0
        self.color_type = -1
        self.planes = 0
        self.interlace = -1
        self.plte: Optional[bytes] = None
        self.trns: Optional[bytes] = None
        self.schedule: list[PassRow] = []
        self.pass_specs: list[dict[str, Any]] = []
        self._configured = False

        # Inflate + row assembly
        self._zlib: Optional[zlib.decompressobj] = None
        self.zlib_clean = False
        self.zlib_failed = False
        self.zlib_error: Optional[str] = None
        self.raw = bytearray()
        self.row_index = 0
        self.prev_recon: list[Optional[bytearray]] = [None] * 7
        self.pass_rows_done = [0] * 7
        self.pass_pixels_done = [0] * 7

        # Pixel canvas (native samples) + per-pixel confirmation mask
        self.canvas: Any = None
        self.known = bytearray()
        self.confirmed_pixels = 0

        # Outputs / terminal state
        self.receipts: list[ScanlineReceipt] = []
        self.final_report: Optional[FinalReport] = None
        self.iend_seen = False
        self.finished = False
        self.decode_error: Optional[str] = None

    # -- public query -------------------------------------------------------

    @property
    def configured(self) -> bool:
        return self._configured

    @property
    def verified(self) -> bool:
        return self.final_report is not None and self.final_report.verified

    def pass_status(self) -> list[dict[str, Any]]:
        out = []
        for spec in self.pass_specs:
            p = spec["pass_index"]
            out.append({
                "pass_no": spec["pass_no"],
                "pass_index": p,
                "geometry": {
                    "x0": spec["x0"], "y0": spec["y0"],
                    "dx": spec["dx"], "dy": spec["dy"],
                },
                "nominal_pixels": spec["nominal_pixels"],
                "delivered_pixels": self.pass_pixels_done[p],
                "rows_total": spec["rows_total"],
                "rows_done": self.pass_rows_done[p],
                "complete": self.pass_rows_done[p] == spec["rows_total"],
            })
        return out

    def unknown_regions(self) -> list[dict[str, Any]]:
        """Faithful Adam7 unknown regions: the not-yet-delivered reduced rows."""
        regions = []
        for spec in self.pass_specs:
            p = spec["pass_index"]
            done_rows = self.pass_rows_done[p]
            remaining_ys = spec["ys"][done_rows:]
            if not remaining_ys:
                continue
            ppr = ((self.width - spec["x0"] + spec["dx"] - 1) // spec["dx"]
                   if spec["x0"] < self.width else 0)
            regions.append({
                "pass_no": spec["pass_no"],
                "pass_index": p,
                "geometry": {
                    "x0": spec["x0"], "y0": spec["y0"],
                    "dx": spec["dx"], "dy": spec["dy"],
                },
                "missing_rows": list(remaining_ys),
                "missing_row_strips": [
                    {"y": y, "x_start": spec["x0"], "x_step": spec["dx"],
                     "pixel_count": ppr}
                    for y in remaining_ys
                ],
                "missing_pixels": ppr * len(remaining_ys),
            })
        return regions

    def confirmed_map(self) -> dict[tuple[int, int], tuple[int, ...]]:
        """Coordinate -> original sample tuple for every confirmed pixel."""
        result: dict[tuple[int, int], tuple[int, ...]] = {}
        if not self._configured:
            return result
        planes = self.planes
        for y in range(self.height):
            for x in range(self.width):
                if not self.known[y * self.width + x]:
                    continue
                base = (y * self.width + x) * planes
                if self.bitdepth > 8:
                    result[(x, y)] = tuple(int(self.canvas[base + c])
                                           for c in range(planes))
                else:
                    result[(x, y)] = tuple(int(self.canvas[base + c])
                                           for c in range(planes))
        return result

    def render_rgba(self,
                    unknown_color: tuple[int, int, int, int] = (226, 226, 226, 255),
                    checker: bool = True,
                    checker_alt: tuple[int, int, int, int] = (246, 246, 246, 255)
                    ) -> bytes:
        """Render the confirmed canvas to 8-bit RGBA bytes (display scaled).

        Unknown coordinates are drawn as a checkerboard so the unfinished
        region is visible rather than silently filled.
        """
        if not self._configured:
            return b""
        w, h, bd, ct, planes = self.width, self.height, self.bitdepth, self.color_type, self.planes
        out = bytearray(w * h * 4)
        palette = None
        if ct == 3 and self.plte:
            palette = [tuple(self.plte[i:i + 3]) for i in range(0, len(self.plte) - 2, 3)]
        for y in range(h):
            for x in range(w):
                o = (y * w + x) * 4
                if not self.known[y * w + x]:
                    col = checker_alt if (checker and ((x + y) & 1)) else unknown_color
                    out[o:o + 4] = bytes(col)
                    continue
                base = (y * w + x) * planes
                s = [int(self.canvas[base + c]) for c in range(planes)]
                if ct == 0:  # L
                    g = native_to_8(s[0], bd)
                    out[o:o + 4] = bytes((g, g, g, 255))
                elif ct == 2:  # RGB
                    out[o:o + 3] = bytes(native_to_8(v, bd) for v in s[:3])
                    out[o + 3] = 255
                elif ct == 4:  # LA
                    g = native_to_8(s[0], bd)
                    a = native_to_8(s[1], bd)
                    out[o:o + 4] = bytes((g, g, g, a))
                elif ct == 6:  # RGBA
                    out[o:o + 4] = bytes(native_to_8(v, bd) for v in s[:4])
                elif ct == 3 and palette is not None:  # palette index
                    idx = s[0]
                    r, g, b = palette[idx % len(palette)]
                    a = self.trns[idx] if self.trns and idx < len(self.trns) else 255
                    out[o:o + 4] = bytes((r, g, b, a))
                else:
                    out[o:o + 4] = bytes((0, 0, 0, 255))
        return bytes(out)

    # -- push API -----------------------------------------------------------

    def feed(self, data: bytes) -> list[ScanlineReceipt]:
        """Feed the next arrival block; return receipts newly produced."""
        if self.finished:
            return []
        if data:
            self.bytes_received += len(data)
            self.buf.extend(data)
        start = len(self.receipts)
        self._pump_transport()
        return self.receipts[start:]

    def finish(self) -> FinalReport:
        """Signal end of arrival (download complete or truncated).

        Produces the terminal :class:`FinalReport` exactly once.
        """
        if self.final_report is not None:
            return self.final_report
        self.finished = True

        # Last chance to consume complete rows already in the raw buffer.
        try:
            self._pump_rows()
        except Adam7FormatError as exc:
            self.decode_error = str(exc)
            self.events.append({"kind": "decode-error", "message": str(exc)})

        # Close the zlib stream so its Adler-32 trailer is checked.
        zlib_clean = False
        if self._zlib is not None and not self.zlib_failed:
            try:
                tail = self._zlib.flush()
                if tail:
                    self.raw.extend(tail)
                    self._pump_rows()
                zlib_clean = bool(self._zlib.eof) and not self.zlib_error
                if not self._zlib.eof:
                    self.zlib_error = "zlib stream did not reach its end"
            except zlib.error as exc:
                self.zlib_error = "zlib: %s" % exc
                self.events.append({"kind": "zlib-error", "message": str(exc)})
        self.zlib_clean = zlib_clean

        report = self._build_final_report()
        self.final_report = report
        self.receipts  # noqa: B018 - keep list as the scanline receipt log
        return report

    # -- transport state machine -------------------------------------------

    def _pump_transport(self) -> None:
        while True:
            state = self.tstate
            if state == "sig":
                if len(self.buf) < 8:
                    return
                sig = bytes(self.buf[:8])
                del self.buf[:8]
                self.consumed += 8
                if sig != PNG_SIGNATURE:
                    raise Adam7FormatError("PNG signature mismatch")
                self.tstate = "hdr"
                continue

            if state == "hdr":
                if len(self.buf) < 8:
                    return
                length, ctype = struct.unpack("!I4s", bytes(self.buf[:8]))
                del self.buf[:8]
                self.consumed += 8
                if length > 2 ** 31 - 1:
                    raise Adam7FormatError("chunk %s too large: %d"
                                           % (ctype.decode("ascii", "replace"), length))
                self.chunk_index += 1
                self._cur = {
                    "index": self.chunk_index,
                    "type": ctype,
                    "length": length,
                    "have": 0,
                    "crc": zlib.crc32(ctype) & 0xFFFFFFFF,
                    "offset": self.consumed - 8,
                    "data": bytearray() if ctype in (b"IHDR", b"PLTE", b"tRNS") else None,
                }
                self.tstate = "data"
                continue

            if state == "data":
                cur = self._cur
                assert cur is not None
                need = cur["length"] - cur["have"]
                if need <= 0:
                    self.tstate = "crc"
                    continue
                if not self.buf:
                    return
                take = min(need, len(self.buf))
                piece = bytes(self.buf[:take])
                del self.buf[:take]
                self.consumed += take
                cur["have"] += take
                cur["crc"] = zlib.crc32(piece, cur["crc"]) & 0xFFFFFFFF
                if cur["data"] is not None:
                    cur["data"].extend(piece)
                self._route_chunk_data(cur, piece)
                if cur["have"] == cur["length"]:
                    self.tstate = "crc"
                continue

            if state == "crc":
                if len(self.buf) < 4:
                    return
                expected_crc = struct.unpack("!I", bytes(self.buf[:4]))[0]
                del self.buf[:4]
                self.consumed += 4
                self._complete_chunk(expected_crc)
                if self.tstate == "done":
                    return
                self.tstate = "hdr"
                continue

            # done
            return

    def _route_chunk_data(self, cur: dict[str, Any], piece: bytes) -> None:
        ctype = cur["type"]
        if ctype == b"IDAT":
            if self._zlib is None and not self.zlib_failed:
                self._zlib = zlib.decompressobj()
            if self._zlib is not None and not self.zlib_failed:
                try:
                    out = self._zlib.decompress(piece)
                except zlib.error as exc:
                    self.zlib_failed = True
                    self.zlib_error = "zlib: %s" % exc
                    self.events.append({
                        "kind": "zlib-error", "chunk_index": cur["index"],
                        "message": str(exc),
                    })
                    return
                if out:
                    self.raw.extend(out)
                    try:
                        self._pump_rows()
                    except Adam7FormatError as exc:
                        self.decode_error = str(exc)
                        self.events.append({"kind": "decode-error",
                                            "message": str(exc)})

    def _complete_chunk(self, crc_from_stream: int) -> None:
        cur = self._cur
        assert cur is not None
        actual = cur["crc"] & 0xFFFFFFFF
        ok = crc_from_stream == actual
        info = ChunkInfo(
            index=cur["index"],
            type=cur["type"].decode("ascii", "replace"),
            length=cur["length"],
            offset=cur["offset"],
            crc_ok=ok,
            expected_crc=crc_from_stream,
            actual_crc=actual,
        )
        self.chunks.append(info)
        self.events.append({
            "kind": "chunk", "index": info.index, "type": info.type,
            "length": info.length, "offset": info.offset, "crc_ok": ok,
        })
        if not ok:
            err = CrcError(info.index, info.type, info.offset,
                           info.expected_crc, info.actual_crc)
            self.crc_errors.append(err)
            self.events.append({"kind": "crc-error", **err.to_dict()})

        ctype = cur["type"]
        if ctype == b"IHDR":
            self._process_ihdr(bytes(cur["data"] or b""))
        elif ctype == b"PLTE":
            self.plte = bytes(cur["data"] or b"")
        elif ctype == b"tRNS":
            self.trns = bytes(cur["data"] or b"")
        elif ctype == b"IEND":
            self.iend_seen = True
            self.tstate = "done"
        self._cur = None

    def _process_ihdr(self, data: bytes) -> None:
        if len(data) != 13:
            raise Adam7FormatError("IHDR chunk has incorrect length %d" % len(data))
        (self.width, self.height, self.bitdepth, self.color_type,
         compression, filtermethod, self.interlace) = struct.unpack("!2I5B", data)
        if self.bitdepth not in VALID_BIT_DEPTHS:
            raise Adam7FormatError("unsupported bit depth %d" % self.bitdepth)
        if self.color_type not in COLOR_TYPE_CHANNELS:
            raise Adam7FormatError("unsupported colour type %d" % self.color_type)
        if self.bitdepth < 8 and self.color_type not in (0, 3):
            raise Adam7FormatError(
                "bit depth %d illegal for colour type %d"
                % (self.bitdepth, self.color_type))
        if self.color_type == 3 and self.bitdepth > 8:
            raise Adam7FormatError("palette images cannot have bit depth %d"
                                   % self.bitdepth)
        if compression != 0 or filtermethod != 0:
            raise Adam7FormatError("unsupported PNG compression/filter method")
        if self.interlace not in (0, 1):
            raise Adam7FormatError("unsupported interlace method %d" % self.interlace)
        self.planes = COLOR_TYPE_CHANNELS[self.color_type]
        self.pass_specs = build_pass_specs(self.width, self.height)
        if self.interlace == 1:
            self.schedule = build_schedule(
                self.width, self.height, self.bitdepth, self.planes)
            self.prev_recon = [None] * 7
        else:
            # Straight (non-interlaced) input: one synthetic full-resolution
            # pass so the same row engine serves it.
            self.schedule = self._straight_schedule()
            self.prev_recon = [None]
        if self.bitdepth > 8:
            self.canvas = array("H", [0]) * (self.width * self.height * self.planes)
        else:
            self.canvas = bytearray(self.width * self.height * self.planes)
        self.known = bytearray(self.width * self.height)
        self._configured = True
        self.events.append({
            "kind": "ihdr", "width": self.width, "height": self.height,
            "bitdepth": self.bitdepth, "color_type": self.color_type,
            "planes": self.planes, "interlace": self.interlace,
            "rows_expected": len(self.schedule),
        })

    def _straight_schedule(self) -> list[PassRow]:
        fu = max(1, (self.bitdepth * self.planes) // 8)
        out = []
        for y in range(self.height):
            ppr = self.width
            rb = (self.bitdepth * self.planes * ppr + 7) // 8
            out.append(PassRow(0, 0, 0, 0, 1, 1, y, 0, 1, ppr, rb, fu))
        return out

    # -- row decoding / receipts -------------------------------------------

    def _pump_rows(self) -> None:
        if not self._configured:
            return
        while self.row_index < len(self.schedule):
            row = self.schedule[self.row_index]
            need = 1 + row.row_bytes
            if len(self.raw) < need:
                return
            filter_type = self.raw[0]
            scan = bytes(self.raw[1:need])
            del self.raw[:need]
            try:
                recon = undo_filter(filter_type, scan,
                                    self.prev_recon[row.pass_index],
                                    row.filter_unit)
            except Adam7FormatError as exc:
                self.decode_error = str(exc)
                self.events.append({"kind": "decode-error", "message": str(exc),
                                    "row_index": self.row_index})
                return
            self.prev_recon[row.pass_index] = recon
            samples = unpack_samples(recon, row.pixel_count,
                                     self.bitdepth, self.planes)

            pixels: list[list[int]] = []
            for i in range(row.pixel_count):
                fx = row.x_start + i * row.x_step
                py = row.y
                base = (py * self.width + fx) * self.planes
                vals = [int(samples[i * self.planes + c])
                        for c in range(self.planes)]
                if self.bitdepth > 8:
                    for c, v in enumerate(vals):
                        self.canvas[base + c] = v
                else:
                    self.canvas[base:base + self.planes] = bytes(vals)
                self.known[py * self.width + fx] = 1
                pixels.append([fx, py] + vals)

            p = row.pass_index
            self.pass_rows_done[p] += 1
            self.pass_pixels_done[p] += row.pixel_count
            self.confirmed_pixels += row.pixel_count
            self.row_index += 1

            receipt = ScanlineReceipt(
                seq=len(self.receipts) + 1,
                pass_no=row.pass_no,
                pass_index=p,
                geometry={
                    "x0": row.x0, "y0": row.y0,
                    "dx": row.dx, "dy": row.dy,
                },
                y=row.y,
                x_start=row.x_start,
                x_step=row.x_step,
                pixel_count=row.pixel_count,
                pixels=pixels,
                cumulative_pixels=self.confirmed_pixels,
                pass_status=self.pass_status(),
                unknown=self.unknown_regions(),
                integrity=self._integrity_snapshot(),
                bytes_received=self.bytes_received,
            )
            self.receipts.append(receipt)

    def _integrity_snapshot(self) -> dict[str, Any]:
        return {
            "chunks_seen": len(self.chunks),
            "crc_errors": len(self.crc_errors),
            "zlib_eof": bool(self._zlib is not None and self._zlib.eof),
            "zlib_error": self.zlib_error,
            "iend_seen": self.iend_seen,
            "verification_state": "pending",
        }

    # -- terminal verdict ----------------------------------------------------

    def _build_final_report(self) -> FinalReport:
        total_pixels = self.width * self.height if self._configured else 0
        all_rows = self._configured and self.row_index >= len(self.schedule)
        no_leftover_raw = len(self.raw) == 0
        crc_bad = len(self.crc_errors) > 0
        headers_ok = self._configured
        transport_closed = self.tstate == "done"
        zlib_ok = self.zlib_clean

        if not headers_ok:
            verdict = "truncated"
            reason = "IHDR/header never completed"
        elif crc_bad:
            verdict = "crc_error"
            bad = ", ".join("#%d %s" % (e.chunk_index, e.type)
                            for e in self.crc_errors)
            reason = "chunk checksum failure(s): %s; pixels may still be readable" % bad
        elif self.decode_error is not None:
            verdict = "decode_error"
            reason = self.decode_error
        elif all_rows and no_leftover_raw and zlib_ok and self.iend_seen and transport_closed:
            verdict = "verified"
            reason = "all Adam7 rows reconstructed; zlib Adler and every chunk CRC and IEND closed"
        else:
            # The arrival ended before the protocol closed: a prefix cut, a
            # missing pass tail, a partial chunk, or an incomplete zlib stream
            # (zlib raising on a short prefix is expected here, not a corrupt
            # decode).  Confirmed rows remain valid append-only pixels.
            verdict = "truncated"
            missing = total_pixels - self.confirmed_pixels
            bits = []
            if not all_rows:
                bits.append("missing %d/%d scanline rows"
                            % (len(self.schedule) - self.row_index,
                               len(self.schedule)))
            if not zlib_ok:
                bits.append("zlib stream not cleanly ended")
            if not self.iend_seen:
                bits.append("IEND absent")
            if not transport_closed:
                bits.append("chunk framing incomplete (state=%s)" % self.tstate)
            if self.zlib_error:
                bits.append(self.zlib_error)
            reason = "download ended early: " + "; ".join(bits)
            if missing:
                reason += " (%d pixels unconfirmed)" % missing

        complete_pixels = bool(headers_ok and self.confirmed_pixels == total_pixels
                               and all_rows)
        return FinalReport(
            verdict=verdict,
            verified=(verdict == "verified"),
            complete_pixels=complete_pixels,
            width=self.width, height=self.height,
            bitdepth=self.bitdepth, color_type=self.color_type,
            planes=self.planes, interlace=self.interlace if self._configured else -1,
            total_pixels=total_pixels,
            confirmed_pixels=self.confirmed_pixels,
            missing_pixels=max(0, total_pixels - self.confirmed_pixels),
            scanline_receipts=len(self.receipts),
            chunks_seen=len(self.chunks),
            crc_errors=list(self.crc_errors),
            zlib_clean=zlib_ok,
            iend_seen=self.iend_seen,
            transport_state=self.tstate,
            bytes_received=self.bytes_received,
            reason=reason,
            pass_status=self.pass_status() if self._configured else [],
            unknown=self.unknown_regions() if self._configured else [],
            events=list(self.events),
        )

    # -- convenience --------------------------------------------------------

    def reports(self) -> Iterator[Any]:
        """Yield every scanline receipt and finally the terminal report."""
        for receipt in self.receipts:
            yield receipt
        if self.final_report is not None:
            yield self.final_report


# ---------------------------------------------------------------------------
# Functional helpers / pull driver
# ---------------------------------------------------------------------------

def decode_bytes(data: bytes, feed_size: Optional[int] = None) -> PreviewDecoder:
    """Decode a complete (or already-truncated) byte string to terminal state."""
    dec = PreviewDecoder()
    if feed_size is None or feed_size <= 0:
        dec.feed(bytes(data))
    else:
        for i in range(0, len(data), feed_size):
            dec.feed(bytes(data[i:i + feed_size]))
    dec.finish()
    return dec


def decode_file(path: str, feed_size: int = 4096) -> PreviewDecoder:
    dec = PreviewDecoder()
    with CountingReader(path) as reader:
        while True:
            block = reader.read(feed_size)
            if not block:
                break
            dec.feed(block)
    dec.finish()
    return dec


@dataclass
class StreamResult:
    decoder: PreviewDecoder
    reader: Optional[CountingReader]
    receipts: list[ScanlineReceipt]
    final: FinalReport
    stopped_after_first: bool = False

    def to_dict(self) -> dict[str, Any]:
        d = self.final.to_dict()
        d["receipts"] = [r.to_dict() for r in self.receipts]
        if self.reader is not None:
            d["read_stats"] = {
                "bytes_read": self.reader.bytes_read,
                "read_calls": self.reader.read_calls,
                "max_read_size": self.reader.max_read_size,
            }
        d["stopped_after_first"] = self.stopped_after_first
        return d


class PreviewStream:
    """Pull-based driver with fixed-size reads and optional early stop."""

    def __init__(self, source: Any, chunk_size: int = 4096,
                 stop_after_first_pixels: bool = False,
                 on_receipt: Optional[Callable[[ScanlineReceipt], None]] = None,
                 on_chunk: Optional[Callable[[int, bytes], None]] = None):
        self.source = source
        self.chunk_size = max(1, int(chunk_size))
        self.stop_after_first_pixels = stop_after_first_pixels
        self.on_receipt = on_receipt
        self.on_chunk = on_chunk
        self.decoder = PreviewDecoder()
        self.reader = CountingReader(source)
        self.receipts: list[ScanlineReceipt] = []
        self.stopped_after_first = False

    def run(self) -> StreamResult:
        try:
            while True:
                block = self.reader.read(self.chunk_size)
                if not block:
                    break
                if self.on_chunk:
                    self.on_chunk(len(self.receipts), block)
                new = self.decoder.feed(block)
                if new:
                    self.receipts.extend(new)
                    if self.on_receipt:
                        for r in new:
                            self.on_receipt(r)
                    if self.stop_after_first_pixels:
                        self.stopped_after_first = True
                        break
            final = self.decoder.finish()
        finally:
            self.reader.close()
        return StreamResult(self.decoder, self.reader, self.receipts,
                           final, self.stopped_after_first)


def run_stream(source: Any, chunk_size: int = 4096,
               stop_after_first_pixels: bool = False,
               on_receipt: Optional[Callable[[ScanlineReceipt], None]] = None
               ) -> StreamResult:
    return PreviewStream(
        source, chunk_size=chunk_size,
        stop_after_first_pixels=stop_after_first_pixels,
        on_receipt=on_receipt,
    ).run()


def iter_receipts(source: Any, chunk_size: int = 4096
                   ) -> Iterator[tuple[PreviewDecoder, Any]]:
    """Yield ``(decoder, receipt)`` for each scanline, then ``(decoder, final)``."""
    stream = PreviewStream(source, chunk_size=chunk_size)
    reader = stream.reader
    try:
        while True:
            block = reader.read(chunk_size)
            if not block:
                break
            for receipt in stream.decoder.feed(block):
                stream.receipts.append(receipt)
                yield stream.decoder, receipt
        final = stream.decoder.finish()
        yield stream.decoder, final
    finally:
        reader.close()


def deliver_first_pixels(source: Any, chunk_size: int = 256) -> StreamResult:
    """Pull only the prefix needed for the first confirmed Adam7 pixels."""
    return run_stream(source, chunk_size=chunk_size,
                      stop_after_first_pixels=True)


# ---------------------------------------------------------------------------
# Tiny RGBA PNG writer (for the CLI -- the demo also uses PyPNG's writer)
# ---------------------------------------------------------------------------

def write_rgba_png(path: str, rgba: bytes, width: int, height: int) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        out = struct.pack("!I", len(data)) + tag + data
        crc = zlib.crc32(tag)
        crc = zlib.crc32(data, crc) & 0xFFFFFFFF
        return out + struct.pack("!I", crc)

    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)  # filter type None
        raw.extend(rgba[y * stride:(y + 1) * stride])
    ihdr = struct.pack("!2I5B", width, height, 8, 6, 0, 0, 0)
    with open(path, "wb") as f:
        f.write(PNG_SIGNATURE)
        f.write(chunk(b"IHDR", ihdr))
        f.write(chunk(b"IDAT", zlib.compress(bytes(raw), 9)))
        f.write(chunk(b"IEND", b""))


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Streaming Adam7 PNG preview decoder with receipts.")
    parser.add_argument("png", help="PNG file to decode incrementally")
    parser.add_argument("--json", dest="json_out", default=None,
                        help="write the full receipt report as JSON")
    parser.add_argument("--preview", default=None,
                        help="write the confirmed-pixel preview as RGBA PNG")
    parser.add_argument("--feed-size", type=int, default=4096,
                        help="arrival block size for the push-style feed "
                             "(1 = byte at a time)")
    parser.add_argument("--first-only", action="store_true",
                        help="stop after the first scanline receipt and report "
                             "real read accounting")
    parser.add_argument("--strict-verified", action="store_true",
                        help="exit non-zero unless the final verdict is verified")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.first_only:
        result = deliver_first_pixels(args.png, chunk_size=max(1, args.feed_size))
        dec, report = result.decoder, result.final
        print(result.receipts[0].format_line() if result.receipts
              else "(no scanline delivered)")
        if result.reader is not None:
            print("read_stats: bytes=%d calls=%d chunk=%d"
                  % (result.reader.bytes_read, result.reader.read_calls,
                     args.feed_size))
    else:
        dec = decode_file(args.png, feed_size=max(1, args.feed_size))
        report = dec.final_report
        assert report is not None
        for receipt in dec.receipts:
            print(receipt.format_line())
        print(report.format_line())

    if args.preview:
        write_rgba_png(args.preview, dec.render_rgba(), dec.width, dec.height)
        print("preview written: %s" % args.preview)

    if args.json_out:
        payload = report.to_dict()
        payload["receipts"] = [r.to_dict() for r in dec.receipts]
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print("json written: %s" % args.json_out)

    if args.strict_verified and not report.verified:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# -- Friendly aliases for callers / generated verifiers ---------------------
Adam7PreviewDecoder = PreviewDecoder
Adam7StreamDecoder = PreviewDecoder
StreamingAdam7Decoder = PreviewDecoder
PreviewReceipt = ScanlineReceipt
Adam7Receipt = ScanlineReceipt
Receipt = ScanlineReceipt
TerminalReceipt = FinalReport
PreviewReport = FinalReport
Adam7FinalReport = FinalReport
