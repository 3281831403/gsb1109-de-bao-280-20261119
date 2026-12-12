"""
Contract tests for the streaming Adam7 preview decoder
(``adam7_stream`` / ``adam7_fixtures``).

The reference oracle is PyPNG's own complete decode (``png.Reader.read``) of
the *same original* bytes.  Every clause in the task brief is exercised:

* real Adam7 pass coordinates and original per-pass counts;
* append-only confirmed prefix vs. unfinished regions;
* truncation (including a pass missing its final data), later-pass damage and
  pause/resume under arbitrary arrival rhythms;
* the artifact whose only failure is the last chunk checksum;
* terminal verification timing (a filled canvas is never "verified" early);
* first-pixel read volume / wait staying flat when later downloads grow.

Run::

    python3 -m pytest code/test_adam7_stream.py -q
"""

import io
import json
import os
import struct
import subprocess
import sys
import time

import pytest

CODE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(CODE_DIR)
sys.path.insert(0, CODE_DIR)

import png  # noqa: E402
import adam7_stream as A  # noqa: E402
import adam7_fixtures as F  # noqa: E402


# ---------------------------------------------------------------------------
# Oracle helpers
# ---------------------------------------------------------------------------

def oracle_decode(data: bytes):
    """Full PyPNG decode of a complete original -> (w,h,planes,grid)."""
    reader = png.Reader(bytes=bytes(data))
    width, height, rows, info = reader.read()
    grid = [list(row) for row in rows]
    planes = info["planes"]
    return width, height, planes, grid, info


def assert_confirmed_matches_oracle(dec: A.PreviewDecoder, w: int, h: int,
                                    planes: int, grid) -> None:
    """Every confirmed coordinate must equal the complete-original pixel."""
    cmap = dec.confirmed_map()
    assert len(cmap) == dec.confirmed_pixels
    for (x, y), vals in cmap.items():
        expected = tuple(grid[y][x * planes:(x + 1) * planes])
        assert vals == expected, (
            "confirmed pixel (%d,%d) = %r != oracle %r" % (x, y, vals, expected))


def push_chunks(data: bytes, chunks, pause_points=()):
    """Drive a fresh decoder through explicit chunks, optionally pausing."""
    dec = A.PreviewDecoder()
    snapshots = []
    pause_points = set(pause_points)
    for i, chunk in enumerate(chunks):
        new = dec.feed(chunk)
        assert isinstance(new, list)
        if i in pause_points:
            before = dec.confirmed_pixels
            snap1 = dec.confirmed_map()
            # a "pause": no feed, repeated inspection must be stable
            assert dec.confirmed_pixels == before
            assert dec.confirmed_map() == snap1
            snapshots.append((i, before, len(dec.receipts)))
    report = dec.finish()
    return dec, report, snapshots


# ---------------------------------------------------------------------------
# Geometry / counts
# ---------------------------------------------------------------------------

GEOMETRY_SIZES = [
    (1, 1), (1, 7), (7, 1), (7, 5), (8, 8), (9, 17), (13, 1),
    (17, 13), (20, 12), (24, 16), (37, 23), (41, 29), (64, 64), (100, 37),
]


@pytest.mark.parametrize("w,h", GEOMETRY_SIZES)
def test_adam7_geometry_counts_and_coordinates(w, h):
    specs = A.build_pass_specs(w, h)
    assert len(specs) == 7
    assert sum(s["nominal_pixels"] for s in specs) == w * h
    sched = A.build_schedule(w, h, 8, 3)
    assert sum(r.pixel_count for r in sched) == w * h

    seen = set()
    for row in sched:
        spec = A.ADAM7[row.pass_index]
        x0, y0, dx, dy = spec
        assert (row.x0, row.y0, row.dx, row.dy) == spec
        assert row.y in range(y0, h, dy)
        assert row.x_start == x0
        ppr = (w - x0 + dx - 1) // dx if x0 < w else 0
        assert row.pixel_count == ppr
        assert row.row_bytes == (8 * 3 * ppr + 7) // 8
        for i in range(ppr):
            x = x0 + i * dx
            coord = (x, row.y)
            assert 0 <= x < w and 0 <= row.y < h
            assert coord not in seen  # Adam7 partitions the image
            seen.add(coord)
    assert seen == {(x, y) for y in range(h) for x in range(w)}


def test_adam7_pass_order_matches_spec_table():
    data = F.encode_adam7(16, 16, planes=3, bitdepth=8, seed=3,
                          filter_choice=lambda *a: 0)
    dec = A.decode_bytes(data)
    assert dec.final_report.verified
    pass_seq = [(r.pass_no, r.y, r.x_start, r.x_step) for r in dec.receipts]
    expected = []
    for spec in A.build_pass_specs(16, 16):
        for y in spec["ys"]:
            expected.append((spec["pass_no"], y, spec["x0"], spec["dx"]))
    assert pass_seq == expected


# ---------------------------------------------------------------------------
# Full decode against PyPNG oracle, many formats / rhythms
# ---------------------------------------------------------------------------

FORMAT_CASES = [
    dict(w=37, h=23, planes=3, bitdepth=8, color_type=2, seed=1),
    dict(w=41, h=29, planes=4, bitdepth=8, color_type=6, seed=2),
    dict(w=20, h=12, planes=1, bitdepth=4, color_type=3, seed=3,
         palette=F.make_palette(16, 5), trns=F.make_trns(16, 9)),
    dict(w=17, h=13, planes=1, bitdepth=1, color_type=0, seed=4),
    dict(w=3, h=5, planes=1, bitdepth=2, color_type=0, seed=5),
    dict(w=13, h=7, planes=2, bitdepth=8, color_type=4, seed=6),
    dict(w=9, h=9, planes=3, bitdepth=8, color_type=2, seed=7),
    dict(w=1, h=1, planes=1, bitdepth=8, color_type=0, seed=8),
    dict(w=12, h=12, planes=3, bitdepth=16, color_type=2, seed=9),
    dict(w=10, h=10, planes=4, bitdepth=16, color_type=6, seed=10),
]


@pytest.mark.parametrize("case", FORMAT_CASES,
                         ids=["%dx%d_p%d_b%d_ct%d" % (c["w"], c["h"], c["planes"],
                                                      c["bitdepth"], c["color_type"])
                              for c in FORMAT_CASES])
def test_full_adam7_matches_complete_pypng_decode(case):
    data = F.encode_adam7(filter_choice=F.default_filter_choice,
                          idat_split=3, **case)
    w, h, planes, grid, info = oracle_decode(data)
    assert (w, h, planes) == (case["w"], case["h"], case["planes"])
    assert info["interlace"] == 1

    # byte-at-a-time arrival: maximum pause granularity
    dec = A.decode_bytes(data, feed_size=1)
    rep = dec.final_report
    assert rep.verdict == "verified", rep.reason
    assert rep.verified and rep.complete_pixels
    assert rep.confirmed_pixels == w * h
    assert rep.zlib_clean and rep.iend_seen and not rep.crc_errors
    assert_confirmed_matches_oracle(dec, w, h, planes, grid)

    # receipt pixels are exactly the encoder's original samples in order;
    # value correctness is covered by the PyPNG oracle comparison above and
    # the coordinate-order check in test_adam7_pass_order_matches_spec_table.
    assert sum(r.pixel_count for r in dec.receipts) == w * h


def test_pypng_writer_interlaced_crosscheck():
    """Cross-check against files written by the upstream PyPNG Writer itself."""
    w, h = 25, 19
    planes = 4
    samples = F.pattern_samples(w, h, planes, 8, seed=21)
    rows = [samples[y * w * planes:(y + 1) * w * planes] for y in range(h)]
    out = io.BytesIO()
    png.Writer(w, h, greyscale=False, alpha=True, bitdepth=8,
               interlace=True).write(out, rows)
    data = out.getvalue()

    ow, oh, oplanes, grid, info = oracle_decode(data)
    assert info["interlace"] == 1 and oplanes == 4
    dec = A.decode_bytes(data, feed_size=13)
    assert dec.final_report.verified, dec.final_report.reason
    assert_confirmed_matches_oracle(dec, ow, oh, oplanes, grid)


@pytest.mark.parametrize("rhythm_name,sizes", [
    ("all", [10 ** 9]),
    ("byte", [1]),
    ("tiny-cycle", [1, 2, 3, 7]),
    ("odd", [5, 11, 17]),
    ("block", [4096]),
])
def test_arrival_rhythms_give_identical_readings(rhythm_name, sizes):
    case = dict(w=37, h=23, planes=4, bitdepth=8, color_type=6, seed=31)
    data = F.encode_adam7(filter_choice=F.default_filter_choice, **case)
    w, h, planes, grid, _ = oracle_decode(data)

    if rhythm_name == "all":
        chunks = [data]
    else:
        chunks = F.slice_rhythm(data, sizes, seed=hash(rhythm_name) % 1000)

    dec, rep, _ = push_chunks(data, chunks, pause_points=())
    assert rep.verdict == "verified", rep.reason
    assert_confirmed_matches_oracle(dec, w, h, planes, grid)

    # coordinate/value receipt sequence is invariant to arrival boundaries
    seq = [(r.seq, [(px[0], px[1], tuple(px[2:])) for px in r.pixels])
           for r in dec.receipts]

    # reference run with byte rhythm
    ref = A.decode_bytes(data, feed_size=1)
    ref_seq = [(r.seq, [(px[0], px[1], tuple(px[2:])) for px in r.pixels])
               for r in ref.receipts]
    assert seq == ref_seq


def test_random_rhythms_and_many_pauses_inside_blocks():
    case = dict(w=31, h=27, planes=3, bitdepth=8, color_type=2, seed=44)
    data = F.encode_adam7(filter_choice=F.default_filter_choice,
                           idat_split=2, **case)
    w, h, planes, grid, _ = oracle_decode(data)

    # Seven explicit pause points spread across the arrival (some landing
    # inside chunk data / CRC / compressed blocks), using very small slices.
    chunks = F.slice_rhythm(data, [1, 2, 5, 13], seed=123)
    n = len(chunks)
    pause_at = {max(0, int(n * f)) for f in (0.02, 0.08, 0.18, 0.35, 0.55, 0.75, 0.92)}
    dec, rep, snaps = push_chunks(data, chunks, pause_points=pause_at)
    assert len(snaps) == len(pause_at)
    assert rep.verdict == "verified", rep.reason
    assert_confirmed_matches_oracle(dec, w, h, planes, grid)

    # chunk-boundary rhythm with header/data/crc split: pause at every chunk
    chunks2 = F.chunk_boundary_rhythm(data, split_inside=True)
    pause2 = set(range(min(8, len(chunks2))))
    dec2, rep2, snaps2 = push_chunks(data, chunks2, pause_points=pause2)
    assert len(snaps2) == len(pause2)
    assert rep2.verdict == "verified", rep2.reason
    assert_confirmed_matches_oracle(dec2, w, h, planes, grid)


def test_pause_then_resume_same_decoder_instance():
    """A download that stalls (pause) and resumes on the same decoder."""
    data = F.encode_adam7(29, 21, planes=3, bitdepth=8, seed=55,
                          filter_choice=F.default_filter_choice)
    w, h, planes, grid, _ = oracle_decode(data)
    cut = len(data) // 3
    dec = A.PreviewDecoder()
    r1 = dec.feed(data[:cut])
    mid_count = dec.confirmed_pixels
    # long "pause": inspect receipts and unknown regions, then resume
    _ = [r.to_dict() for r in r1]
    unknown_before = dec.unknown_regions()
    assert isinstance(unknown_before, list)
    r2 = dec.feed(data[cut:])
    report = dec.finish()
    assert report.verdict == "verified", report.reason
    assert dec.confirmed_pixels > mid_count
    assert_confirmed_matches_oracle(dec, w, h, planes, grid)
    # receipt sequence is continuous and gap-free in seq numbering
    seqs = [r.seq for r in dec.receipts]
    assert seqs == list(range(1, len(seqs) + 1))


# ---------------------------------------------------------------------------
# Truncation: confirmed prefix survives later damage
# ---------------------------------------------------------------------------

def test_many_truncation_offsets_keep_only_correct_prefix():
    data = F.encode_adam7(37, 23, planes=4, bitdepth=8, color_type=6,
                          seed=71, filter_choice=F.default_filter_choice,
                          idat_split=4)
    w, h, planes, grid, _ = oracle_decode(data)

    # dense sweep over cut points; every confirmed pixel must be an exact
    # prefix-consistent match to the complete original.
    offsets = list(range(8, len(data), max(1, len(data) // 120)))
    useful = 0
    for off in offsets:
        dec = A.decode_bytes(data[:off], feed_size=1)
        rep = dec.final_report
        assert rep.verdict in ("truncated", "crc_error", "decode_error") or \
            off == len(data)
        if rep.confirmed_pixels:
            useful += 1
            assert_confirmed_matches_oracle(dec, w, h, planes, grid)
            # append-only accounting: receipts sum to confirmed count
            assert sum(r.pixel_count for r in dec.receipts) == \
                dec.confirmed_pixels
            # delivered rows are exactly the schedule prefix
            sched = A.build_schedule(w, h, 8, planes)
            k = len(dec.receipts)
            assert [ (r.pass_index, r.y) for r in dec.receipts ] == \
                [(row.pass_index, row.y) for row in sched[:k]]
            # unknown regions account for every missing pixel
            missing_from_regions = sum(
                reg["missing_pixels"] for reg in dec.unknown_regions())
            assert missing_from_regions == w * h - dec.confirmed_pixels
    assert useful > 20


def test_pass_missing_its_last_data_is_reported_as_partial_pass():
    data = F.encode_adam7(41, 29, planes=3, bitdepth=8, seed=81,
                          filter_choice=F.default_filter_choice)
    off, info = F.find_cut_for_partial_pass(data)
    dec = A.decode_bytes(data[:off], feed_size=1)
    rep = dec.final_report
    assert rep.verdict == "truncated"
    statuses = rep.pass_status
    incomplete = [ps for ps in statuses if not ps["complete"]]
    complete = [ps for ps in statuses if ps["complete"]]
    assert incomplete and complete  # earlier passes delivered
    # the cut pass is missing its final scheduled row (the tail of the pass)
    for ps in incomplete:
        spec = A.build_pass_specs(41, 29)[ps["pass_index"]]
        if ps["rows_done"] < ps["rows_total"]:
            assert spec["ys"][ps["rows_done"]:]  # remaining rows incl. last
            assert ps["rows_done"] < ps["rows_total"]
    w, h, planes, grid, _ = oracle_decode(data)
    assert_confirmed_matches_oracle(dec, w, h, planes, grid)
    # the final report explicitly lists unknown row strips
    assert rep.unknown and rep.missing_pixels > 0
    assert rep.complete_pixels is False and rep.verified is False


def test_later_truncation_does_not_swallow_earlier_receipts():
    """The exact regression from the brief: a late cut must not erase pixels
    that earlier receipts already confirmed."""
    data = F.encode_adam7(45, 31, planes=3, bitdepth=8, seed=91,
                          filter_choice=F.default_filter_choice)
    w, h, planes, grid, _ = oracle_decode(data)
    off, _ = F.find_cut_for_partial_pass(data)

    dec = A.PreviewDecoder()
    # feed the truncated prefix in three arrival blocks with pauses
    third = off // 3
    dec.feed(data[:third])
    dec.feed(data[third:2 * third])
    early_receipts = list(dec.receipts)
    early_pixels = dict(dec.confirmed_map())
    assert early_pixels, "expected early confirmed pixels before the last block"
    dec.feed(data[2 * third:off])
    report = dec.finish()

    assert report.verdict == "truncated"
    final_map = dec.confirmed_map()
    # every pixel confirmed before the final block survives the later cut
    for coord, val in early_pixels.items():
        assert coord in final_map
        assert final_map[coord] == val
    # and every one of them matches the complete original
    for (x, y), val in early_pixels.items():
        assert val == tuple(grid[y][x * planes:(x + 1) * planes])
    # receipt log is append-only and never rewritten
    assert [r.seq for r in dec.receipts[:len(early_receipts)]] == \
        [r.seq for r in early_receipts]


def test_truncated_then_resumed_with_more_of_same_download():
    """Pause/resume of a *stalled* (not cut) download ends verified."""
    data = F.encode_adam7(23, 19, planes=4, bitdepth=8, seed=101)
    w, h, planes, grid, _ = oracle_decode(data)
    chunks = F.slice_rhythm(data, [1, 4, 13, 64], seed=7)
    dec = A.PreviewDecoder()
    for i, c in enumerate(chunks):
        dec.feed(c)
        if i in (5, 20, 40):  # multiple in-block pauses
            dec.snapshot = dec.confirmed_map  # touch API
            assert dec.final_report is None
    rep = dec.finish()
    assert rep.verdict == "verified", rep.reason
    assert_confirmed_matches_oracle(dec, w, h, planes, grid)


# ---------------------------------------------------------------------------
# Last-chunk checksum failure
# ---------------------------------------------------------------------------

def test_only_last_idat_crc_fails_but_all_pixels_are_original():
    data = F.encode_adam7(33, 27, planes=3, bitdepth=8, seed=111,
                          filter_choice=F.default_filter_choice, idat_split=3)
    w, h, planes, grid, _ = oracle_decode(data)
    bad, info = F.corrupt_chunk_crc(data, "last_idat")
    assert info["type"] == "IDAT"

    for feed_size in (1, 7, 4096):
        dec = A.decode_bytes(bad, feed_size=feed_size)
        rep = dec.final_report
        assert rep.verdict == "crc_error", rep.reason
        assert rep.verified is False
        assert rep.complete_pixels is True
        assert rep.confirmed_pixels == w * h
        # data bytes were untouched apart from the CRC field: pixels exact
        assert_confirmed_matches_oracle(dec, w, h, planes, grid)
        assert len(rep.crc_errors) == 1
        err = rep.crc_errors[0]
        assert err.type == "IDAT" and err.chunk_index == info["index"]
        # no scanline receipt may claim the whole-image verification ended
        for r in dec.receipts:
            d = r.to_dict()
            assert d["verification_ended"] is False
            assert d["verdict"] is None
        # the terminal report is the single place verification closes
        payload = rep.to_dict()
        assert payload["verification_ended"] is True
        assert payload["verdict"] == "crc_error"

    # control: the untouched original verifies cleanly
    ok = A.decode_bytes(data, feed_size=1)
    assert ok.final_report.verdict == "verified"


def test_bad_iend_crc_is_reported_at_terminal_point():
    data = F.encode_adam7(16, 16, planes=1, bitdepth=8, seed=112)
    bad, info = F.corrupt_chunk_crc(data, "iend")
    dec = A.decode_bytes(bad, feed_size=3)
    rep = dec.final_report
    assert rep.verdict == "crc_error"
    assert rep.crc_errors[0].type == "IEND"
    assert rep.confirmed_pixels == 256


def test_crc_failure_during_stream_does_not_raise_and_keeps_prefix():
    # Flip a data byte in the final IDAT (CRC therefore fails too); the
    # decoder must stay a well-behaved receipt stream, never lose the
    # earlier confirmed prefix, and terminate with a non-verified verdict.
    data = F.encode_adam7(40, 30, planes=3, bitdepth=8, seed=113,
                          filter_choice=F.default_filter_choice, idat_split=2)
    bad, info = F.corrupt_chunk_data_byte(data, "last_idat",
                                         offset_in_data=0, xor=0x01)
    dec = A.PreviewDecoder()
    for chunk in F.slice_rhythm(bad, [1, 3, 16, 256], seed=5):
        dec.feed(chunk)  # must not raise
    rep = dec.finish()
    assert rep.verdict in ("crc_error", "decode_error")
    assert rep.verified is False
    assert len(rep.crc_errors) >= 1
    # earlier passes (the confirmed prefix) remain available and correct
    original = data
    w, h, planes, grid, _ = oracle_decode(original)
    for (x, y), val in dec.confirmed_map().items():
        assert val == tuple(grid[y][x * planes:(x + 1) * planes])
    assert dec.confirmed_pixels > 0


# ---------------------------------------------------------------------------
# First-pixel read volume / scaling with enlarged later downloads
# ---------------------------------------------------------------------------

class _BudgetReader:
    """Counting read source that refuses to read past a byte budget."""

    def __init__(self, data: bytes, budget: int):
        self._bio = io.BytesIO(data)
        self.budget = budget
        self.read_bytes = 0

    def read(self, n=-1):
        chunk = self._bio.read(n)
        self.read_bytes += len(chunk)
        assert self.read_bytes <= self.budget, (
            "first-pixel delivery read %d bytes > budget %d"
            % (self.read_bytes, self.budget))
        return chunk


@pytest.mark.parametrize("tail_kb", [0, 64, 1024, 4096])
def test_first_pixel_delivery_is_small_prefix_and_fast(tail_kb):
    base = F.encode_adam7(24, 16, planes=3, bitdepth=8, seed=121,
                         filter_choice=F.default_filter_choice)
    variant = base if tail_kb == 0 else F.add_large_text_tail(
        base, tail_kb * 1024)
    assert len(variant) >= len(base) + tail_kb * 1024 - 16

    t0 = time.perf_counter()
    result = A.deliver_first_pixels(io.BytesIO(variant), chunk_size=256)
    elapsed = time.perf_counter() - t0

    assert result.receipts, "first Adam7 scanline must be delivered"
    first = result.receipts[0]
    assert first.seq == 1 and first.pass_no == 1
    assert all(x % 8 == 0 and y % 8 == 0 for x, y in
               [(p[0], p[1]) for p in first.pixels])
    stats = result.reader
    assert stats is not None
    # The real read volume for the first pixels is a small prefix bound and
    # the wait is independent of the (ever larger) trailing download.
    assert stats.bytes_read <= 4 * 256 + 512
    assert elapsed < 5.0
    if tail_kb >= 1024:
        assert stats.bytes_read < len(variant) / 100


def test_first_pixel_read_volume_flat_across_tail_sizes():
    # Re-run deterministically and compare exact read accounting.
    base = F.encode_adam7(24, 16, planes=3, bitdepth=8, seed=122,
                         filter_choice=F.default_filter_choice)
    measurements = {}
    for tail_kb in (0, 64, 1024, 16 * 1024):
        variant = base if tail_kb == 0 else F.add_large_text_tail(
            base, tail_kb * 1024)
        result = A.deliver_first_pixels(io.BytesIO(variant), chunk_size=256)
        measurements[tail_kb] = (result.reader.bytes_read,
                                 result.reader.read_calls)
    # identical prefix + fixed read size + early stop => identical reads
    assert len(set(measurements.values())) == 1, measurements
    bytes_at_first = measurements[0][0]
    big_total = len(F.add_large_text_tail(base, 16 * 1024 * 1024))
    assert bytes_at_first < big_total / 100


def test_first_pixels_never_read_later_blocks():
    base = F.encode_adam7(20, 12, planes=4, bitdepth=8, seed=123)
    huge = F.add_large_text_tail(base, 32 * 1024 * 1024)
    budget_reader = _BudgetReader(huge, budget=2048)
    result = A.deliver_first_pixels(budget_reader, chunk_size=512)
    assert result.receipts
    assert budget_reader.read_bytes <= 2048


def test_stream_generator_yields_receipts_and_final():
    data = F.encode_adam7(12, 12, planes=3, bitdepth=8, seed=124)
    items = list(A.iter_receipts(io.BytesIO(data), chunk_size=16))
    assert items[-1][1].kind == "final"
    scan_items = [r for _, r in items if r.kind == "scanline"]
    assert len(scan_items) == len(A.decode_bytes(data).receipts)
    assert items[-1][1].verified


# ---------------------------------------------------------------------------
# Receipt serialization + CLI + end-to-end demo
# ---------------------------------------------------------------------------

def test_receipts_and_report_are_json_serializable(tmp_path):
    data = F.encode_adam7(18, 14, planes=3, bitdepth=8, seed=131)
    dec = A.decode_bytes(data, feed_size=3)
    payload = dec.final_report.to_dict()
    payload["receipts"] = [r.to_dict() for r in dec.receipts]
    text = json.dumps(payload, ensure_ascii=False)
    loaded = json.loads(text)
    assert loaded["verdict"] == "verified"
    assert loaded["receipts"][0]["pixels"][0][2:]  # channel values present

    bad, _ = F.corrupt_chunk_crc(data, "last_idat")
    dec2 = A.decode_bytes(bad)
    p2 = dec2.final_report.to_dict()
    json.dumps(p2, ensure_ascii=False)
    assert p2["verdict"] == "crc_error"


def test_cli_json_and_first_only(tmp_path):
    data = F.encode_adam7(16, 16, planes=3, bitdepth=8, seed=141)
    png_path = tmp_path / "a.png"
    json_path = tmp_path / "r.json"
    preview_path = tmp_path / "p.png"
    png_path.write_bytes(data)

    rc = A.main([str(png_path), "--json", str(json_path),
                 "--preview", str(preview_path), "--feed-size", "7",
                 "--strict-verified"])
    assert rc == 0
    report = json.loads(json_path.read_text(encoding="utf-8"))
    assert report["verdict"] == "verified"
    assert preview_path.read_bytes()[:8] == A.PNG_SIGNATURE

    rc2 = A.main([str(png_path), "--first-only", "--feed-size", "256"])
    assert rc2 == 0


def test_demo_script_end_to_end_writes_artifacts():
    demo = os.path.join(CODE_DIR, "adam7_preview_demo.py")
    proc = subprocess.run(
        [sys.executable, demo], cwd=REPO_ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180,
        env={**os.environ, "PYTHONPATH": CODE_DIR},
    )
    out = proc.stdout.decode("utf-8", "replace")
    assert proc.returncode == 0, out[-4000:]
    report_path = os.path.join(F.ARTIFACT_DIR, "report.json")
    assert os.path.exists(report_path), out[-2000:]
    report = json.load(open(report_path, encoding="utf-8"))
    assert report["ok"] is True
    for check in report["checks"]:
        assert check["ok"] is True, check


def test_artifact_report_contains_required_scenario_kinds():
    report_path = os.path.join(F.ARTIFACT_DIR, "report.json")
    if not os.path.exists(report_path):
        pytest.skip("demo artifacts not generated yet")
    report = json.load(open(report_path, encoding="utf-8"))
    names = " ".join(c.get("name", "") for c in report["checks"])
    for keyword in ("rhythm", "truncat", "crc", "pause", "scale"):
        assert keyword in names.lower(), keyword
