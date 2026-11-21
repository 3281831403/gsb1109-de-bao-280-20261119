# -*- coding: utf-8 -*-
"""
Tests for the existing read interfaces (`read`, `asDirect`, `asRGBA`,
`asRGBA8`) in preparation for downstream consumers switching their
PNG parsing to RGBA8.

Every fixture below is assembled from standalone chunk bytes:
literal IHDR / PLTE / tRNS / IDAT payloads plus a CRC computed with
``zlib.crc32`` (a PNG rule, not production code).  The production
``png.Writer`` is never used, so the expectations come from the fixed
raw chunks, the channel layout, and the PNG specification -- not from
a write/read round-trip through production code.

Fixtures:

* ``_indexed_png()`` -- colour type 3, bit depth 2, 8x4, three IDAT
  chunks.  Its palette reuses one RGB colour under two indices that
  differ only in alpha, and its tRNS is short: the last two palette
  entries have no tRNS data and default to opaque.
* ``_rgba_png()`` -- colour type 6, bit depth 8, displaying exactly
  the same colours as the indexed image.
* ``_corrupt_indexed_png()`` -- byte-identical to the good indexed
  file except for the CRC of the *last* IDAT chunk.  Its first rows
  (the previously deliverable preview) are identical to the complete
  good samples; the checksum failure only surfaces when decoding
  reaches the last IDAT.  This failure genuinely exists on the
  current maintenance branch and is preserved here as re-runnable
  evidence; the production interface is not changed.
* ``_grey2_png()`` -- colour type 0, bit depth 2, with a tRNS naming
  grey code 1 as the transparent original code; the adjacent valid
  code 2 (and the extremes 0 and 3) stay in the pixels as a truth
  control.
"""

import struct
import unittest
import zlib

import png

_SIG = b"\x89PNG\r\n\x1a\n"


# --- chunk assembly (PNG rules only; no production Writer) ----------

def _chunk(tag, data, crc=None):
    """Assemble one PNG chunk from standalone bytes.

    `crc` may be supplied to deliberately mis-mark a chunk;
    otherwise the CRC is computed per the PNG specification.
    """
    if crc is None:
        crc = zlib.crc32(tag)
        crc = zlib.crc32(data, crc)
    return (
        struct.pack("!L", len(data))
        + tag
        + data
        + struct.pack("!I", crc & 0xFFFFFFFF)
    )


def _ihdr(width, height, bitdepth, colortype):
    return _chunk(
        b"IHDR",
        struct.pack("!LLBBBBB", width, height, bitdepth, colortype, 0, 0, 0),
    )


def _walk_chunks(data):
    """Yield (tag, payload, crc_ok) for each chunk in a PNG byte string."""
    assert data[:8] == _SIG
    pos = 8
    while pos < len(data):
        (length,) = struct.unpack("!L", data[pos : pos + 4])
        tag = data[pos + 4 : pos + 8]
        payload = data[pos + 8 : pos + 8 + length]
        (crc,) = struct.unpack("!I", data[pos + 8 + length : pos + 12 + length])
        expect = zlib.crc32(tag)
        expect = zlib.crc32(payload, expect)
        yield tag, payload, crc == expect
        pos += 12 + length


# --- the indexed image (colour type 3, bit depth 2, 8x4) -------------

# Palette (PLTE): indices 0 and 2 share the same RGB colour;
# they only differ in alpha (see tRNS below).
_PALETTE_RGB = [
    (200, 120, 120),  # index 0, alpha  80 via tRNS
    (50, 99, 50),     # index 1, alpha  50 via tRNS
    (200, 120, 120),  # index 2, same RGB as index 0, opaque
    (255, 255, 255),  # index 3, opaque
]
_PLTE = bytes(v for rgb in _PALETTE_RGB for v in rgb)

# Short tRNS: only covers indices 0 and 1.  PNG rule (11tRNS):
# palette entries beyond the tRNS data default to opaque (255).
_TRNS = bytes([80, 50])

# Expected RGBA per palette index (the display colours):
# tRNS values for indices 0..1, opaque tail for indices 2..3.
_PALETTE_RGBA = [
    (200, 120, 120, 80),
    (50, 99, 50, 50),
    (200, 120, 120, 255),
    (255, 255, 255, 255),
]

# The 2-bit index image, 8x4.  Each row packs into 2 bytes
# (4 pixels per byte, most significant bits first).
_INDEX_ROWS = [
    [0, 1, 2, 3, 0, 1, 2, 3],
    [2, 2, 0, 0, 1, 1, 3, 3],
    [3, 3, 3, 3, 0, 0, 0, 0],
    [1, 2, 1, 2, 1, 2, 1, 2],
]

# Expected display colours: each index expanded through palette+tRNS.
_RGBA_ROWS = [[_PALETTE_RGBA[i] for i in row] for row in _INDEX_ROWS]

# IDAT payloads of the indexed image, as three standalone chunks.
# Concatenated they inflate to the scanlines
#   00 1B 1B / 00 A0 5F / 00 FF 00 / 00 66 66
# (filter type 0, then the 2 packed bytes of each row).
_INDEXED_IDATS = [
    bytes.fromhex("789c6390966658"),
    bytes.fromhex("10cff09f81212d"),
    bytes.fromhex("0d0010090301"),
]


def _indexed_png():
    return (
        _SIG
        + _ihdr(8, 4, 2, 3)
        + _chunk(b"PLTE", _PLTE)
        + _chunk(b"tRNS", _TRNS)
        + b"".join(_chunk(b"IDAT", d) for d in _INDEXED_IDATS)
        + _chunk(b"IEND", b"")
    )


def _corrupt_indexed_png():
    """The good indexed file with only the LAST IDAT's CRC corrupted."""
    bad_crc = zlib.crc32(b"IDAT")
    bad_crc = zlib.crc32(_INDEXED_IDATS[-1], bad_crc) ^ 0xFFFFFFFF
    return (
        _SIG
        + _ihdr(8, 4, 2, 3)
        + _chunk(b"PLTE", _PLTE)
        + _chunk(b"tRNS", _TRNS)
        + b"".join(_chunk(b"IDAT", d) for d in _INDEXED_IDATS[:-1])
        + _chunk(b"IDAT", _INDEXED_IDATS[-1], crc=bad_crc)
        + _chunk(b"IEND", b"")
    )


def _rgba_png():
    """A plain RGBA8 image displaying the same colours as the indexed one."""
    scanlines = b"".join(
        b"\x00" + bytes(v for px in row for v in px) for row in _RGBA_ROWS
    )
    return (
        _SIG
        + _ihdr(8, 4, 8, 6)
        + _chunk(b"IDAT", zlib.compress(scanlines))
        + _chunk(b"IEND", b"")
    )


# --- the 2-bit greyscale truth control (colour type 0, 4x2) ----------

# tRNS names grey code 1 as the transparent original code;
# the adjacent valid code 2 (and the extremes 0 and 3) stay opaque.
_GREY_ROWS = [
    [0, 1, 2, 3],
    [1, 2, 1, 2],
]
_GREY_TRNS = struct.pack("!H", 1)

# IDAT payload: inflates to the scanlines 00 1B / 00 66
# (filter type 0, then one packed byte per row).
_GREY_IDAT = bytes.fromhex("789c63906648030000bb0082")

# asDirect: LA at bit depth 2 (maxval 3);
# only the transparent original code 1 gets alpha 0.
_GREY_LA_ROWS = [
    [0, 3, 1, 0, 2, 3, 3, 3],
    [1, 0, 2, 3, 1, 0, 2, 3],
]

# asRGBA: RGBA at bit depth 2.
_GREY_RGBA2_ROWS = [
    [0, 0, 0, 3, 1, 1, 1, 0, 2, 2, 2, 3, 3, 3, 3, 3],
    [1, 1, 1, 0, 2, 2, 2, 3, 1, 1, 1, 0, 2, 2, 2, 3],
]

# asRGBA8: codes scaled by round(v * 255/3) = v * 85;
# alpha 0 for the transparent code, 255 otherwise.
_GREY_RGBA8_ROWS = [
    [0, 0, 0, 255, 85, 85, 85, 0, 170, 170, 170, 255, 255, 255, 255, 255],
    [85, 85, 85, 0, 170, 170, 170, 255, 85, 85, 85, 0, 170, 170, 170, 255],
]


def _grey2_png():
    return (
        _SIG
        + _ihdr(4, 2, 2, 0)
        + _chunk(b"tRNS", _GREY_TRNS)
        + _chunk(b"IDAT", _GREY_IDAT)
        + _chunk(b"IEND", b"")
    )


def _flat(rows):
    """Flatten boxed RGBA rows to plain value rows."""
    return [[v for px in row for v in px] for row in rows]


class TestFixtures(unittest.TestCase):
    """Pin the standalone chunk fixtures to the PNG rules."""

    def test_indexed_fixture_is_multi_idat_with_short_trns(self):
        chunks = list(_walk_chunks(_indexed_png()))
        tags = [tag for tag, _, _ in chunks]
        self.assertEqual(
            tags,
            [b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IDAT", b"IDAT", b"IEND"],
        )
        self.assertTrue(all(ok for _, _, ok in chunks))
        payloads = {tag: payload for tag, payload, _ in chunks}
        self.assertEqual(payloads[b"PLTE"], _PLTE)
        self.assertEqual(payloads[b"tRNS"], _TRNS)
        # tRNS is genuinely short: 2 alpha bytes for 4 palette entries.
        self.assertLess(len(_TRNS), len(_PLTE) // 3)

    def test_indexed_idats_inflate_to_expected_scanlines(self):
        raw = zlib.decompress(b"".join(_INDEXED_IDATS))
        self.assertEqual(raw, bytes.fromhex("001b1b00a05f00ff00006666"))
        # PNG rules: filter byte 0 (None) per row; 2-bit codes pack
        # 4 pixels per byte, most significant bits first.
        rows = []
        for y in range(4):
            scanline = raw[y * 3 : (y + 1) * 3]
            self.assertEqual(scanline[0], 0)
            codes = []
            for byte in scanline[1:]:
                codes.extend(
                    [(byte >> 6) & 3, (byte >> 4) & 3, (byte >> 2) & 3, byte & 3]
                )
            rows.append(codes)
        self.assertEqual(rows, _INDEX_ROWS)

    def test_corrupt_fixture_differs_only_in_last_idat_crc(self):
        good = list(_walk_chunks(_indexed_png()))
        bad = list(_walk_chunks(_corrupt_indexed_png()))
        # Same chunk sequence, same payloads: only CRC bytes differ.
        self.assertEqual([tag for tag, _, _ in good], [tag for tag, _, _ in bad])
        self.assertEqual(
            [payload for _, payload, _ in good],
            [payload for _, payload, _ in bad],
        )
        self.assertTrue(all(ok for _, _, ok in good))
        idat_positions = [
            i for i, (tag, _, _) in enumerate(bad) if tag == b"IDAT"
        ]
        self.assertEqual(len(idat_positions), 3)
        bad_positions = [i for i, (_, _, ok) in enumerate(bad) if not ok]
        self.assertEqual(bad_positions, [idat_positions[-1]])

    def test_grey_idat_inflates_to_expected_scanlines(self):
        raw = zlib.decompress(_GREY_IDAT)
        self.assertEqual(raw, bytes.fromhex("001b0066"))
        rows = []
        for y in range(2):
            scanline = raw[y * 2 : (y + 1) * 2]
            self.assertEqual(scanline[0], 0)
            (byte,) = scanline[1:]
            rows.append(
                [(byte >> 6) & 3, (byte >> 4) & 3, (byte >> 2) & 3, byte & 3]
            )
        self.assertEqual(rows, _GREY_ROWS)


class TestReadEntryPoints(unittest.TestCase):
    """Compare the actual results of read/asDirect/asRGBA/asRGBA8."""

    def test_read_gives_raw_2bit_indices(self):
        width, height, rows, info = png.Reader(bytes=_indexed_png()).read()
        self.assertEqual((width, height), (8, 4))
        self.assertEqual(info["planes"], 1)
        self.assertEqual(info["bitdepth"], 2)
        self.assertFalse(info["alpha"])
        self.assertFalse(info["greyscale"])
        self.assertEqual([list(row) for row in rows], _INDEX_ROWS)
        # The palette carries the short-tRNS opaque tail.
        self.assertEqual([tuple(px) for px in info["palette"]], _PALETTE_RGBA)

    def test_asdirect_expands_palette_to_rgba8(self):
        _, _, rows, info = png.Reader(bytes=_indexed_png()).asDirect()
        self.assertEqual(info["planes"], 4)
        self.assertEqual(info["bitdepth"], 8)
        self.assertTrue(info["alpha"])
        self.assertFalse(info["colormap"])
        self.assertEqual([list(row) for row in rows], _flat(_RGBA_ROWS))

    def test_layers_deliver_the_same_samples(self):
        # The raw indices, expanded through the palette reported at
        # the raw layer, are the same batch of samples that every
        # higher layer delivers.
        _, _, raw_rows, raw_info = png.Reader(bytes=_indexed_png()).read()
        palette = [tuple(px) for px in raw_info["palette"]]
        expanded = [
            [v for i in row for v in palette[i]]
            for row in [list(r) for r in raw_rows]
        ]
        self.assertEqual(expanded, _flat(_RGBA_ROWS))
        for entry in ("asDirect", "asRGBA", "asRGBA8"):
            with self.subTest(entry=entry):
                _, _, rows, info = getattr(
                    png.Reader(bytes=_indexed_png()), entry
                )()
                self.assertEqual(info["planes"], 4)
                self.assertEqual(info["bitdepth"], 8)
                self.assertTrue(info["alpha"])
                self.assertEqual([list(r) for r in rows], expanded)

    def test_indexed_and_plain_rgba_display_same_colours(self):
        _, _, indexed_rows, _ = png.Reader(bytes=_indexed_png()).asRGBA8()
        _, _, rgba_rows, rgba_info = png.Reader(bytes=_rgba_png()).read()
        self.assertEqual(rgba_info["planes"], 4)
        self.assertEqual(rgba_info["bitdepth"], 8)
        self.assertTrue(rgba_info["alpha"])
        rgba_rows = [list(r) for r in rgba_rows]
        self.assertEqual([list(r) for r in indexed_rows], rgba_rows)
        self.assertEqual(rgba_rows, _flat(_RGBA_ROWS))


class TestGrey2TruthControl(unittest.TestCase):
    """2-bit greyscale with a transparent original code."""

    def test_read_gives_raw_codes_and_transparent_metadata(self):
        _, _, rows, info = png.Reader(bytes=_grey2_png()).read()
        self.assertEqual([list(row) for row in rows], _GREY_ROWS)
        self.assertEqual(info["bitdepth"], 2)
        self.assertEqual(info["planes"], 1)
        self.assertTrue(info["greyscale"])
        self.assertFalse(info["alpha"])
        self.assertEqual(info["transparent"], (1,))

    def test_asdirect_marks_only_the_transparent_code(self):
        _, _, rows, info = png.Reader(bytes=_grey2_png()).asDirect()
        self.assertEqual(info["planes"], 2)
        self.assertEqual(info["bitdepth"], 2)
        self.assertTrue(info["alpha"])
        self.assertEqual([list(row) for row in rows], _GREY_LA_ROWS)
        # The transparent original code 1 gets alpha 0;
        # the adjacent valid code 2 stays opaque (maxval 3).
        la = _GREY_LA_ROWS[0]
        self.assertEqual(la[2 * 1 + 1], 0)
        self.assertEqual(la[2 * 2 + 1], 3)

    def test_asrgba_and_asrgba8_rescale_consistently(self):
        _, _, rows2, info2 = png.Reader(bytes=_grey2_png()).asRGBA()
        self.assertEqual(info2["bitdepth"], 2)
        self.assertEqual(info2["planes"], 4)
        self.assertEqual([list(row) for row in rows2], _GREY_RGBA2_ROWS)

        _, _, rows8, info8 = png.Reader(bytes=_grey2_png()).asRGBA8()
        self.assertEqual(info8["bitdepth"], 8)
        self.assertEqual([list(row) for row in rows8], _GREY_RGBA8_ROWS)
        # PNG-consistent rescale: round(v * 255/3) == v * 85.
        for row2, row8 in zip(_GREY_RGBA2_ROWS, _GREY_RGBA8_ROWS):
            self.assertEqual([v * 85 for v in row2], row8)


class TestInterleavedFirstRowProtocol(unittest.TestCase):
    """Pause after each entry point's first row, check row and
    metadata, then interleave the continuation of another image."""

    _ENTRIES = ("read", "asDirect", "asRGBA", "asRGBA8")

    def _expected_indexed(self, entry):
        if entry == "read":
            return _INDEX_ROWS, dict(
                planes=1, bitdepth=2, alpha=False, greyscale=False
            )
        return _flat(_RGBA_ROWS), dict(
            planes=4, bitdepth=8, alpha=True, greyscale=False
        )

    def test_first_row_pause_then_interleave(self):
        expected_rgba = _flat(_RGBA_ROWS)
        for entry in self._ENTRIES:
            with self.subTest(entry=entry):
                expected_indexed, indexed_meta = self._expected_indexed(entry)

                _, _, rows_a, info_a = getattr(
                    png.Reader(bytes=_indexed_png()), entry
                )()
                # Pause after the first row of the indexed image:
                # check the actual row and the metadata.
                first_a = list(next(rows_a))
                self.assertEqual(first_a, expected_indexed[0])
                for key, value in indexed_meta.items():
                    self.assertEqual(info_a[key], value, key)

                # Open the plain RGBA image and take its first row.
                _, _, rows_b, info_b = getattr(
                    png.Reader(bytes=_rgba_png()), entry
                )()
                first_b = list(next(rows_b))
                self.assertEqual(first_b, expected_rgba[0])
                self.assertEqual(info_b["planes"], 4)
                self.assertEqual(info_b["bitdepth"], 8)

                # Interleave the remaining rows of both images.
                for y in range(1, 4):
                    self.assertEqual(list(next(rows_b)), expected_rgba[y])
                    self.assertEqual(list(next(rows_a)), expected_indexed[y])
                self.assertRaises(StopIteration, next, rows_a)
                self.assertRaises(StopIteration, next, rows_b)


class TestCorruptLastIDAT(unittest.TestCase):
    """The corrupt file's first rows are deliverable; the failure is
    genuinely exposed later, on the current maintenance branch."""

    def test_first_row_matches_but_full_read_fails(self):
        expected = _flat(_RGBA_ROWS)
        _, _, rows, _ = png.Reader(bytes=_corrupt_indexed_png()).asRGBA8()

        # The previously deliverable preview: identical to the
        # complete good samples.  A first-row check alone would
        # report success here -- that is the illusion.
        delivered = [list(next(rows))]
        self.assertEqual(delivered[0], expected[0])

        # Continuing the read first exposes the failure when the
        # decoder reaches the last IDAT: rows 0..2 are delivered,
        # pulling row index 3 raises the checksum error.
        failure_row = None
        try:
            for row in rows:
                delivered.append(list(row))
        except png.ChunkError as e:
            failure_row = len(delivered)
            self.assertIn("Checksum error", str(e))
            self.assertIn("IDAT", str(e))
        self.assertEqual(failure_row, 3)
        self.assertEqual(delivered, expected[:3])

    def test_failure_not_attributed_to_concurrent_reader(self):
        expected = _flat(_RGBA_ROWS)
        _, _, good_rows, _ = png.Reader(bytes=_rgba_png()).read()
        _, _, bad_rows, _ = png.Reader(bytes=_corrupt_indexed_png()).asRGBA8()

        # Both readers are active; both first rows are the same
        # display colours.
        self.assertEqual(list(next(bad_rows)), expected[0])
        self.assertEqual(list(next(good_rows)), expected[0])

        # Interleave: the good reader keeps delivering while the
        # corrupt one is still active; the ChunkError is raised by
        # the corrupt reader's own iterator, at its row index 3.
        failure = None
        for y in range(1, 4):
            self.assertEqual(list(next(good_rows)), expected[y])
            try:
                self.assertEqual(list(next(bad_rows)), expected[y])
            except png.ChunkError as e:
                failure = (y, e)
        self.assertIsNotNone(failure)
        self.assertEqual(failure[0], 3)
        self.assertIn("IDAT", str(failure[1]))
        # The concurrently active good reader delivered every row
        # and is exhausted normally: the failure is not its.
        self.assertRaises(StopIteration, next, good_rows)


class TestEmbeddedIllusions(unittest.TestCase):
    """Each embedded error is proven to fail independently."""

    def test_normalized_result_cannot_impersonate_raw_indices(self):
        # The raw layer delivers the original 2-bit indices ...
        _, _, raw_rows, raw_info = png.Reader(bytes=_indexed_png()).read()
        raw_first = list(next(raw_rows))
        self.assertEqual(raw_first, _INDEX_ROWS[0])
        self.assertEqual(raw_info["planes"], 1)
        self.assertEqual(raw_info["bitdepth"], 2)
        self.assertLessEqual(max(raw_first), 3)

        # ... the normalized layer delivers RGBA8 samples.
        _, _, norm_rows, norm_info = png.Reader(bytes=_indexed_png()).asRGBA8()
        norm_first = list(next(norm_rows))
        self.assertEqual(norm_first, _flat(_RGBA_ROWS)[0])
        self.assertEqual(norm_info["planes"], 4)
        self.assertEqual(norm_info["bitdepth"], 8)

        # A monitor that passed the normalized row off as "the
        # original indices" (source format wrong, first colours
        # right) is caught three independent ways:
        self.assertNotEqual(len(norm_first), len(raw_first))
        self.assertGreater(max(norm_first), 3)
        self.assertNotEqual(norm_info["bitdepth"], raw_info["bitdepth"])
        # The genuine relationship between the layers is the palette,
        # not an identity:
        palette = [tuple(px) for px in raw_info["palette"]]
        self.assertEqual(
            norm_first, [v for i in raw_first for v in palette[i]]
        )

    def test_short_trns_tail_is_opaque_not_transparent(self):
        # PNG rule: palette entries beyond the tRNS data are opaque.
        _, _, rows, info = png.Reader(bytes=_indexed_png()).read()
        list(rows)
        palette = [tuple(px) for px in info["palette"]]
        self.assertEqual([px[3] for px in palette], [80, 50, 255, 255])

        # The embedded error: treating the missing tRNS tail as
        # transparent.  Its model genuinely differs from reality.
        wrong_alpha = list(_TRNS) + [0] * (len(_PALETTE_RGB) - len(_TRNS))
        self.assertEqual(wrong_alpha[2:], [0, 0])
        wrong_palette = [
            rgb + (a,) for rgb, a in zip(_PALETTE_RGB, wrong_alpha)
        ]
        self.assertNotEqual(palette, wrong_palette)

        # The actual samples carry alpha 255 at pixels using the
        # tail entries (indices 2 and 3 both appear in row 0).
        _, _, rgba_rows, _ = png.Reader(bytes=_indexed_png()).asRGBA8()
        first = list(next(rgba_rows))
        actual_alpha = first[3::4]
        self.assertEqual(
            actual_alpha, [_PALETTE_RGBA[i][3] for i in _INDEX_ROWS[0]]
        )
        self.assertEqual(actual_alpha[2:], [255, 255, 80, 50, 255, 255])
        # Under the illusion those tail pixels would be transparent:
        illusion_alpha = [wrong_palette[i][3] for i in _INDEX_ROWS[0]]
        self.assertNotEqual(actual_alpha, illusion_alpha)

    def test_preview_row_is_not_image_completion(self):
        # The embedded error: reporting completion once the preview
        # (first row) is decoded.  On the corrupt file that report
        # is a genuine, re-runnable failure of the monitor: the
        # preview succeeds and matches the good samples ...
        _, _, rows, _ = png.Reader(bytes=_corrupt_indexed_png()).asRGBA8()
        preview = list(next(rows))
        self.assertEqual(preview, _flat(_RGBA_ROWS)[0])
        # ... but the image is not complete: continuing exposes the
        # corrupt last IDAT, first at row index 3.
        delivered = 1
        with self.assertRaises(png.ChunkError):
            for _ in rows:
                delivered += 1
        self.assertEqual(delivered, 3)


if __name__ == "__main__":
    unittest.main(__name__)
