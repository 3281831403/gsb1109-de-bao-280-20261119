#!/usr/bin/env python3
"""
End-to-end scenario demonstration for the streaming Adam7 preview decoder.

Runs every situation described in the task brief against real Adam7 PNGs
built by ``adam7_fixtures`` and cross-checked with PyPNG's complete decoder,
then writes machine-readable receipts and preview images into
``artifacts/adam7_preview/``.

Exit code is 0 only if every scenario check passes.

Run from anywhere::

    python3 code/adam7_preview_demo.py
"""

from __future__ import annotations

import io
import json
import os
import platform
import sys
import time

CODE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(CODE_DIR)
sys.path.insert(0, CODE_DIR)

import adam7_stream as A  # noqa: E402
import adam7_fixtures as F  # noqa: E402
import png  # noqa: E402

ART = F.ARTIFACT_DIR
os.makedirs(ART, exist_ok=True)

CHECKS: list[dict] = []


def check(name: str, ok: bool, detail=None) -> None:
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail or {}})
    print("[%s] %s %s" % ("PASS" if ok else "FAIL", name,
                          json.dumps(detail or {}, ensure_ascii=False)[:400]))


def write_json(name: str, obj) -> str:
    path = os.path.join(ART, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, default=str)
    return path


def oracle(data: bytes):
    reader = png.Reader(bytes=data)
    width, height, rows, info = reader.read()
    grid = [list(row) for row in rows]
    return width, height, info["planes"], grid


def matches_oracle(dec: A.PreviewDecoder, w: int, h: int, planes: int,
                   grid) -> bool:
    for (x, y), vals in dec.confirmed_map().items():
        if vals != tuple(grid[y][x * planes:(x + 1) * planes]):
            return False
    return True


def write_rgba_preview(path: str, dec: A.PreviewDecoder) -> None:
    rgba = dec.render_rgba()
    w, h = dec.width, dec.height
    rows = [bytearray(rgba[y * w * 4:(y + 1) * w * 4]) for y in range(h)]
    bio = io.BytesIO()
    png.Writer(w, h, greyscale=False, alpha=True, bitdepth=8).write(bio, rows)
    with open(path, "wb") as f:
        f.write(bio.getvalue())


def receipt_bundle(dec: A.PreviewDecoder, report: A.FinalReport) -> dict:
    return {
        "report": report.to_dict(),
        "receipts": [r.to_dict() for r in dec.receipts],
    }


# ---------------------------------------------------------------------------
# Scenario 1: different arrival rhythms, identical final reading
# ---------------------------------------------------------------------------

def scenario_rhythms() -> bytes:
    data = F.encode_adam7(
        37, 23, planes=4, bitdepth=8, color_type=6, seed=201,
        filter_choice=F.default_filter_choice, idat_split=3)
    w, h, planes, grid = oracle(data)
    rhythms = {
        "whole": [data],
        "byte": F.slice_rhythm(data, [1]),
        "tiny-cycle": F.slice_rhythm(data, [1, 2, 3, 7], seed=11),
        "odd-blocks": F.slice_rhythm(data, [5, 11, 17], seed=12),
        "chunk-boundaries": F.chunk_boundary_rhythm(data),
    }
    summary = {}
    all_ok = True
    ref_seq = None
    for name, chunks in rhythms.items():
        dec = A.PreviewDecoder()
        for chunk in chunks:
            dec.feed(chunk)
        rep = dec.finish()
        ok = (rep.verdict == "verified"
              and rep.confirmed_pixels == w * h
              and matches_oracle(dec, w, h, planes, grid))
        seq = [(r.pass_no, r.y, r.x_start, r.x_step,
                tuple(tuple(p[2:]) for p in r.pixels)) for r in dec.receipts]
        if ref_seq is None:
            ref_seq = seq
        else:
            ok = ok and seq == ref_seq
        all_ok = all_ok and ok
        summary[name] = {
            "verdict": rep.verdict,
            "receipt_rows": rep.scanline_receipts,
            "confirmed_pixels": rep.confirmed_pixels,
            "chunks_fed": len(chunks),
            "match_complete_decode": matches_oracle(dec, w, h, planes, grid),
            "receipt_order_invariant": seq == ref_seq,
        }
    write_json("rhythm_compare.json", summary)
    check("rhythm-arrival-equivalence", all_ok, summary)
    with open(os.path.join(ART, "full_reference_rhythm.png"), "wb") as f:
        f.write(data)
    return data


# ---------------------------------------------------------------------------
# Scenario 2: multiple in-block pauses then resume
# ---------------------------------------------------------------------------

def scenario_pause_resume(data: bytes) -> None:
    w, h, planes, grid = oracle(data)
    chunks = F.slice_rhythm(data, [1, 4, 13, 64], seed=21)
    pause_at = {max(0, int(len(chunks) * f))
                for f in (0.03, 0.12, 0.28, 0.45, 0.65, 0.88)}
    dec = A.PreviewDecoder()
    pause_log = []
    for i, chunk in enumerate(chunks):
        dec.feed(chunk)
        if i in pause_at:
            n1 = dec.confirmed_pixels
            m1 = dec.confirmed_map()
            # pause: repeated inspection is stable and no terminal verdict yet
            stable = dec.confirmed_pixels == n1 and dec.confirmed_map() == m1
            pause_log.append({
                "after_chunk": i, "chunk_len": len(chunk),
                "confirmed_pixels": n1, "receipts": len(dec.receipts),
                "terminal_yet": dec.final_report is not None, "stable": stable,
            })
    rep = dec.finish()
    ok = (rep.verdict == "verified"
          and all(p["stable"] and not p["terminal_yet"] for p in pause_log)
          and matches_oracle(dec, w, h, planes, grid)
          and [r.seq for r in dec.receipts] == list(range(1, len(dec.receipts) + 1)))
    write_json("pause_resume.json", {"pauses": pause_log,
                                     "final": rep.to_dict()})
    check("pause-resume-multiple-inside-blocks", ok,
          {"pauses": len(pause_log), "verdict": rep.verdict,
           "pixels": rep.confirmed_pixels})


# ---------------------------------------------------------------------------
# Scenario 3: truncation -- a pass missing its tail, prefix never swallowed
# ---------------------------------------------------------------------------

def scenario_truncation() -> bytes:
    data = F.encode_adam7(
        41, 29, planes=3, bitdepth=8, color_type=2, seed=202,
        filter_choice=F.default_filter_choice, idat_split=4)
    w, h, planes, grid = oracle(data)
    off, info = F.find_cut_for_partial_pass(data)

    # Feed the truncated prefix in three blocks with a pause between, to also
    # exercise the resume path on the way to the truncation terminal state.
    dec = A.PreviewDecoder()
    t1 = off // 3
    t2 = 2 * off // 3
    dec.feed(data[:t1])
    early = dict(dec.confirmed_map())
    dec.feed(data[t1:t2])
    dec.feed(data[t2:off])
    rep = dec.finish()

    final_map = dec.confirmed_map()
    early_survives = all(coord in final_map and final_map[coord] == val
                         for coord, val in early.items())
    oracle_ok = matches_oracle(dec, w, h, planes, grid)
    incomplete = [ps for ps in rep.pass_status if not ps["complete"]]
    has_partial_pass = bool(incomplete) and any(
        ps["rows_done"] < ps["rows_total"] for ps in incomplete)
    ok = (rep.verdict == "truncated" and not rep.verified
          and 0 < rep.confirmed_pixels < w * h
          and early_survives and oracle_ok and has_partial_pass)

    write_json("receipts_truncated.json", receipt_bundle(dec, rep))
    write_json("truncation_summary.json", {
        "cut_offset": off, "cut_fraction": round(off / len(data), 4),
        "scan_info": info,
        "early_pixels_before_last_blocks": len(early),
        "early_pixels_survive_later_cut": early_survives,
        "oracle_match": oracle_ok,
        "unknown_regions": rep.unknown,
        "reason": rep.reason,
    })
    write_rgba_preview(os.path.join(ART, "preview_truncated.png"), dec)
    with open(os.path.join(ART, "full_reference_truncation.png"), "wb") as f:
        f.write(data)
    check("truncation-keeps-confirmed-prefix", ok, {
        "cut_fraction": round(off / len(data), 3),
        "confirmed": rep.confirmed_pixels, "total": w * h,
        "incomplete_passes": [p["pass_no"] for p in incomplete],
        "early_survives": early_survives, "oracle_match": oracle_ok,
    })
    return data


# ---------------------------------------------------------------------------
# Scenario 4: only the last chunk checksum fails
# ---------------------------------------------------------------------------

def scenario_last_crc() -> None:
    data = F.encode_adam7(
        33, 27, planes=3, bitdepth=8, color_type=2, seed=203,
        filter_choice=F.default_filter_choice, idat_split=3)
    w, h, planes, grid = oracle(data)
    bad, info = F.corrupt_chunk_crc(data, "last_idat")

    dec = A.decode_bytes(bad, feed_size=1)
    rep = dec.final_report
    oracle_ok = matches_oracle(dec, w, h, planes, grid)
    timing_ok = all(not r.to_dict()["verification_ended"] for r in dec.receipts)
    ok = (rep.verdict == "crc_error" and not rep.verified
          and rep.complete_pixels and rep.confirmed_pixels == w * h
          and oracle_ok and len(rep.crc_errors) == 1
          and rep.crc_errors[0].type == "IDAT"
          and rep.crc_errors[0].chunk_index == info["index"]
          and timing_ok)

    write_json("receipts_last_chunk_crc.json", receipt_bundle(dec, rep))
    write_rgba_preview(os.path.join(ART, "preview_last_chunk_crc.png"), dec)
    with open(os.path.join(ART, "full_reference_last_crc.png"), "wb") as f:
        f.write(data)
    check("last-chunk-crc-failure-still-delivers-pixels", ok, {
        "bad_chunk": info, "verdict": rep.verdict,
        "pixels": rep.confirmed_pixels, "oracle_match": oracle_ok,
        "no_early_success": timing_ok, "reason": rep.reason,
    })


# ---------------------------------------------------------------------------
# Scenario 5: first-pixel read volume stays flat as later download grows
# ---------------------------------------------------------------------------

def scenario_scale() -> None:
    base = F.encode_adam7(
        24, 16, planes=3, bitdepth=8, color_type=2, seed=204,
        filter_choice=F.default_filter_choice)
    rows = []
    measurements = {}
    for tail_kb in (0, 64, 1024, 16 * 1024):
        variant = base if tail_kb == 0 else F.add_large_text_tail(
            base, tail_kb * 1024)
        t0 = time.perf_counter()
        result = A.deliver_first_pixels(io.BytesIO(variant), chunk_size=256)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        first = result.receipts[0]
        measurements[str(tail_kb) + "kb"] = {
            "total_bytes": len(variant),
            "bytes_read_for_first_pixels": result.reader.bytes_read,
            "read_calls": result.reader.read_calls,
            "elapsed_ms": round(elapsed_ms, 3),
            "first_receipt_seq": first.seq,
            "first_pass": first.pass_no,
            "first_pixel_coords": first.pixels[:3],
        }
    reads = {m["bytes_read_for_first_pixels"] for m in measurements.values()}
    calls = {m["read_calls"] for m in measurements.values()}
    flat = len(reads) == 1 and len(calls) == 1
    bounded = next(iter(reads)) <= 4 * 256 + 512
    fast = all(m["elapsed_ms"] < 2000 for m in measurements.values())

    # Explicit budget reader proves later blocks are never read.
    huge = F.add_large_text_tail(base, 32 * 1024 * 1024)

    class Budget:
        def __init__(self, d, budget):
            self.bio = io.BytesIO(d)
            self.budget = budget
            self.n = 0

        def read(self, n=-1):
            c = self.bio.read(n)
            self.n += len(c)
            assert self.n <= self.budget
            return c

    budget = Budget(huge, 2048)
    result = A.deliver_first_pixels(budget, chunk_size=512)
    budget_ok = bool(result.receipts) and budget.n <= 2048

    write_json("scale_first_pixel_reads.json", measurements)
    ok = flat and bounded and fast and budget_ok
    check("scale-first-pixel-reads-flat", ok, {
        "read_values": sorted(reads), "read_calls": sorted(calls),
        "bounded_prefix": bounded, "budget_reader_bytes": budget.n,
        "largest_total_mb": round(len(huge) / 1048576, 1),
    })


# ---------------------------------------------------------------------------
# Scenario 6: format coverage (palette / 1-bit / 16-bit)
# ---------------------------------------------------------------------------

def scenario_formats() -> None:
    cases = [
        ("palette4", dict(w=20, h=12, planes=1, bitdepth=4, color_type=3,
                          seed=301, palette=F.make_palette(16, 5),
                          trns=F.make_trns(16, 9))),
        ("grey1", dict(w=17, h=13, planes=1, bitdepth=1, color_type=0, seed=302)),
        ("rgb16", dict(w=12, h=12, planes=3, bitdepth=16, color_type=2, seed=303)),
        ("rgba8", dict(w=19, h=11, planes=4, bitdepth=8, color_type=6, seed=304)),
    ]
    detail = {}
    all_ok = True
    for name, kw in cases:
        data = F.encode_adam7(filter_choice=F.default_filter_choice, **kw)
        w, h, planes, grid = oracle(data)
        dec = A.decode_bytes(data, feed_size=5)
        ok = dec.final_report.verified and matches_oracle(
            dec, w, h, planes, grid)
        all_ok = all_ok and ok
        detail[name] = {"verified": dec.final_report.verified,
                        "pixels": dec.confirmed_pixels, "oracle_match": ok}
    write_json("format_coverage.json", detail)
    check("format-coverage", all_ok, detail)


def main() -> int:
    print("Adam7 streaming preview demo  (python %s)" % platform.python_version())
    t0 = time.perf_counter()
    scenario_rhythms()
    # reuse the rhythm fixture bytes for pause/resume by rebuilding is wasteful;
    # scenario_rhythms wrote the file; rebuild the same bytes deterministically:
    rhythm_data = F.encode_adam7(
        37, 23, planes=4, bitdepth=8, color_type=6, seed=201,
        filter_choice=F.default_filter_choice, idat_split=3)
    scenario_pause_resume(rhythm_data)
    scenario_truncation()
    scenario_last_crc()
    scenario_scale()
    scenario_formats()

    report = {
        "ok": all(c["ok"] for c in CHECKS),
        "elapsed_seconds": round(time.perf_counter() - t0, 3),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "artifact_dir": ART,
        "checks": CHECKS,
        "artifacts": sorted(
            n for n in os.listdir(ART) if os.path.isfile(os.path.join(ART, n))),
    }
    path = write_json("report.json", report)
    print("\nreport written: %s" % path)
    print("ALL SCENARIOS PASSED" if report["ok"] else "SOME SCENARIOS FAILED")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
