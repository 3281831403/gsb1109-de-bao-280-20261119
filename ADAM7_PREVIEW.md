# Streaming Adam7 preview with receipts

This directory adds a **streaming, receipt-driven Adam7 (PNG interlace method 1)
preview decoder** to PyPNG.  It solves the failure mode described by the task:
a progressive preview must not announce "whole image complete" while the
download is still running, and a later truncation must never erase pixels that
were already confirmed by an earlier Adam7 pass.

The implementation is stdlib-only and does not modify the existing
`code/png.py` decoder; it reuses the same Adam7 geometry and the same five
PNG filter reversal semantics.

## Files

| File | Role |
| --- | --- |
| `code/adam7_stream.py` | The decoder library: chunk framing, incremental zlib, per-scanline filter reversal, coordinate receipts, terminal verdict, counting pull reader, CLI. |
| `code/adam7_fixtures.py` | Deterministic Adam7 PNG encoder + truncation / CRC-damage / large-tail / arrival-rhythm helpers used by tests and the demo. |
| `code/test_adam7_stream.py` | 51 contract tests mapping every clause of the brief to an executable assertion (oracle = PyPNG's own complete `png.Reader.read()`). |
| `code/adam7_preview_demo.py` | End-to-end scenario runner; writes receipts, comparison PNGs and `artifacts/adam7_preview/report.json`. |
| `adam7_preview.py` | Root-level import shim (`import adam7_preview as ap`). |
| `artifacts/adam7_preview/` | Generated evidence: per-scenario JSON receipts, summaries and preview images. |

## Run the checks

```sh
# Contract suite (fast, no third-party dependencies beyond pytest)
python3 -m pytest code/test_adam7_stream.py -q

# End-to-end scenarios and artifact regeneration
python3 code/adam7_preview_demo.py

# CLI on any Adam7 PNG: incremental feed + JSON receipt report
python3 code/adam7_stream.py some_interlaced.png --feed-size 1 \
    --json /tmp/receipts.json --preview /tmp/preview.png
```

The demo exits `0` only when every scenario check passes and writes
`artifacts/adam7_preview/report.json` with `"ok": true`.

## The delivery contract

### 1. Real Adam7 coordinates and original counts

The seven passes use the PNG table

```
pass 1: (x0,y0,dx,dy) = (0,0, 8,8)   pass 2: (4,0, 8,8)
pass 3: (0,4, 4,8)   pass 4: (2,0, 4,4)
pass 5: (0,2, 2,4)   pass 6: (1,0, 2,2)
pass 7: (0,1, 1,2)
```

For every reduced scanline the decoder emits one `ScanlineReceipt` containing
the **real full-image coordinates** (`x = x0 + i*dx`, `y`), the **original
pixel count** of that reduced row (`ceil((W-x0)/dx)`), and the original
sample values at native bit depth (palette images carry palette indices;
16-bit values stay big-endian integers).  The pass counts partition
`W*H` exactly, including sizes that are not multiples of 8.

### 2. Confirmed prefix vs. unfinished region

Pixels are delivered only when a complete reduced scanline has been
decompressed and its filter reversed (the previous reduced row of the same
pass is always already available).  Delivery is therefore an **append-only
prefix of the Adam7 row schedule**:

* `decoder.receipts` / each `receipt.pixels` — newly confirmed original
  pixels, in stream order, with monotonic `seq` and `cumulative_pixels`;
* `decoder.confirmed_map()` — the current coordinate → sample tuple map;
* `decoder.pass_status()` — per-pass `nominal_pixels`,
  `delivered_pixels`, `rows_total`, `rows_done`, `complete`;
* `decoder.unknown_regions()` — the exact not-yet-delivered reduced row
  strips (`pass_no`, geometry, `missing_rows`, `missing_row_strips`,
  `missing_pixels`);
* `decoder.render_rgba()` — an 8-bit RGBA canvas where confirmed pixels are
  shown (native values scaled only for display) and unknown coordinates are
  a checkerboard, so an unfinished area is never silently filled.

A later truncation, a missing tail of one pass, or a CRC failure in a later
chunk never removes or rewrites earlier receipts.  The tests
`test_later_truncation_does_not_swallow_earlier_receipts` and
`test_many_truncation_offsets_keep_only_correct_prefix` prove this over a
dense sweep of cut offsets: every confirmed pixel equals the complete
original decode.

### 3. Pauses inside blocks, arrival rhythms and resumes

The push API accepts arbitrary byte boundaries; a "pause" is simply stopping
`feed()` and inspecting the decoder, then continuing on the same instance:

```python
dec = ap.PreviewDecoder()
for block in arrival_blocks:          # block sizes 1, 209, 4096, chunks, ...
    receipts = dec.feed(block)       # 0..n receipts; safe at any boundary
report = dec.finish()                # terminal FinalReport
```

There is also a pull driver with real read accounting:

```python
result = ap.run_stream(source, chunk_size=512)          # reads until EOF
first  = ap.deliver_first_pixels(source, chunk_size=256) # stops after row 1
result.reader.bytes_read / .read_calls                  # actual source reads
```

`test_arrival_rhythms_give_identical_readings`,
`test_random_rhythms_and_many_pauses_inside_blocks` and
`test_pause_then_resume_same_decoder_instance` assert that byte-at-a-time,
tiny-cycle, fixed-block, chunk-boundary and multi-pause/resume arrivals
produce the identical receipt coordinate/value sequence and, for complete
bytes, a verified final image equal to PyPNG's full decode.

### 4. Truncation and the last-chunk checksum failure

`FinalReport.verdict` is one of:

| verdict | meaning |
| --- | --- |
| `verified` | all Adam7 rows reconstructed **and** the zlib Adler stream ended cleanly **and** every chunk CRC matched **and** `IEND` was seen and framing closed. This is the *only* success. |
| `crc_error` | one or more chunk CRCs failed (the report lists chunk index/type/offset/expected/actual). Pixels may still all be readable when only the checksum field is bad; the image is still not declared verified. |
| `truncated` | the arrival ended before the protocol closed (cut file, missing pass tail, partial chunk/CRC, incomplete zlib stream, missing IEND). `confirmed_pixels` is the valid prefix; `missing_pixels` is the unknown remainder. |
| `decode_error` | a hard content decode failure (invalid filter type / unsupported geometry). |

Every scanline receipt carries `integrity.verification_state = "pending"` and
`verification_ended = false`; only the terminal `FinalReport` carries
`verification_ended = true` and the verdict.  A canvas that is already full
therefore can never produce an early success: the
`test_only_last_idat_crc_fails_but_all_pixels_are_original` scenario flips
only the last IDAT chunk's CRC, decodes every pixel equal to the original,
and still ends `crc_error` with exactly one CRC error at the last IDAT.

### 5. First-pixel cost does not grow with the later download

The transport parser routes IDAT payload bytes to the decompressor as soon as
they arrive (it never waits for a whole IDAT chunk or for later chunks), and
the pull driver stops immediately after the first scanline receipt.  The
scaling scenario builds one small Adam7 prefix and appends `tEXt` tails of
0 / 64 KiB / 1 MiB / 16 MiB before `IEND`.  Measured with
`chunk_size=256` (see `artifacts/adam7_preview/scale_first_pixel_reads.json`):

```
tail 0      B   total 948 B      bytes_read_for_first_pixels = 256 (1 read)
tail 64 KiB     total 66,504 B   bytes_read = 256 (1 read)
tail 1 MiB      total 1,049,544 B  bytes_read = 256 (1 read)
tail 16 MiB     total 16,778,184 B bytes_read = 256 (1 read)
```

The first receipt is always pass 1 `seq=1` at coordinates
`(0,0),(8,0),(16,0),...`; elapsed time stays sub-millisecond-to-few-ms and
does not scale with the tail.  A budgeted reader test
(`test_first_pixels_never_read_later_blocks`) proves the decoder never pulls
the 32 MiB trailing region.

## Receipt JSON shape (summary)

`ScanlineReceipt.to_dict()`:

```json
{
  "kind": "scanline", "seq": 7, "pass": 3, "pass_index": 2,
  "geometry": {"x0": 0, "y0": 4, "dx": 4, "dy": 8},
  "y": 12, "x_start": 0, "x_step": 4, "pixel_count": 11,
  "pixels": [[0, 12, 12, 200, 255], [4, 12, 9, 18, 240]],
  "cumulative_pixels": 168,
  "pass_status": [ {"pass_no": 1, "nominal_pixels": 24,
                    "delivered_pixels": 24, "rows_total": 4,
                    "rows_done": 4, "complete": true}, "..."],
  "unknown": [ {"pass_no": 6, "missing_rows": [0,2,...],
               "missing_row_strips": [...], "missing_pixels": 330} ],
  "integrity": {"chunks_seen": 6, "crc_errors": 0,
                "zlib_eof": false, "iend_seen": false,
                "verification_state": "pending"},
  "bytes_received": 755, "verification_ended": false, "verdict": null
}
```

`FinalReport.to_dict()` adds the terminal verdict, counts, CRC error list,
`zlib_clean`, `iend_seen`, transport state, reason, per-pass status and the
event log.

## Scenario ↔ evidence index

| Brief clause | Executable check | Artifact |
| --- | --- | --- |
| Real pass coordinates / original counts | `test_adam7_geometry_counts_and_coordinates`, `test_adam7_pass_order_matches_spec_table` | — |
| All formats match complete decode | `test_full_adam7_matches_complete_pypng_decode` (L 1/2/4/8, palette 4-bit+tRNS, LA, RGB, RGBA, RGB16) | `format_coverage.json` |
| PyPNG Writer cross-check | `test_pypng_writer_interlaced_crosscheck` | — |
| Arrival rhythms invariant | `test_arrival_rhythms_give_identical_readings` | `rhythm_compare.json` |
| Pauses inside blocks / resume | `test_random_rhythms_and_many_pauses_inside_blocks`, `test_pause_then_resume_same_decoder_instance` | `pause_resume.json` |
| Truncation / missing pass tail | `test_pass_missing_its_last_data_is_reported_as_partial_pass`, `test_many_truncation_offsets_keep_only_correct_prefix` | `receipts_truncated.json`, `truncation_summary.json`, `preview_truncated.png` |
| Later cut must not swallow earlier pixels | `test_later_truncation_does_not_swallow_earlier_receipts` | `receipts_truncated.json` |
| Last chunk CRC only | `test_only_last_idat_crc_fails_but_all_pixels_are_original`, `test_bad_iend_crc_is_reported_at_terminal_point` | `receipts_last_chunk_crc.json`, `preview_last_chunk_crc.png` |
| Corrupt data byte / prefix survival | `test_crc_failure_during_stream_does_not_raise_and_keeps_prefix` | — |
| First-pixel read / wait scaling | `test_first_pixel_read_volume_flat_across_tail_sizes`, `test_first_pixel_delivery_is_small_prefix_and_fast`, `test_first_pixels_never_read_later_blocks` | `scale_first_pixel_reads.json` |
| CLI / JSON / demo | `test_cli_json_and_first_only`, `test_demo_script_end_to_end_writes_artifacts` | `report.json` |

All comparisons use the complete original decoded by the unmodified
`png.Reader` as the oracle; truncated inputs are compared only on the
coordinates the decoder actually confirmed, and every one of those must match
the complete image.
