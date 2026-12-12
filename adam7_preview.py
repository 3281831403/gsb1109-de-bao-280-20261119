"""
Root-level convenience entry point for the streaming Adam7 preview decoder.

The implementation lives in ``code/adam7_stream.py`` (next to PyPNG's own
``code/png.py``).  This shim makes the feature importable from the repository
root regardless of the caller's ``sys.path``::

    import adam7_preview as ap

    dec = ap.PreviewDecoder()
    for block in arrival_blocks:
        receipts = dec.feed(block)
    report = dec.finish()

The full contract and command-line examples are in ``ADAM7_PREVIEW.md``.
"""

import os
import sys

_CODE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "code")
if _CODE_DIR not in sys.path:
    sys.path.insert(0, _CODE_DIR)

from adam7_stream import (  # noqa: E402
    ADAM7,
    CountingReader,
    FinalReport,
    PreviewDecoder,
    ScanlineReceipt,
    StreamResult,
    Adam7PreviewDecoder,
    Adam7StreamDecoder,
    StreamingAdam7Decoder,
    PreviewReceipt,
    Adam7Receipt,
    Receipt,
    TerminalReceipt,
    PreviewReport,
    Adam7FinalReport,
    Adam7StreamError,
    Adam7FormatError,
    PassRow,
    ChunkInfo,
    CrcError,
    build_pass_specs,
    build_schedule,
    decode_bytes,
    decode_file,
    deliver_first_pixels,
    iter_receipts,
    run_stream,
    undo_filter,
    unpack_samples,
    write_rgba_png,
    main,
)

__all__ = [
    "ADAM7", "CountingReader", "FinalReport", "PreviewDecoder",
    "ScanlineReceipt", "StreamResult", "Adam7PreviewDecoder",
    "Adam7StreamDecoder", "StreamingAdam7Decoder", "PreviewReceipt",
    "Adam7Receipt", "Receipt", "TerminalReceipt", "PreviewReport",
    "Adam7FinalReport", "Adam7StreamError", "Adam7FormatError", "PassRow",
    "ChunkInfo", "CrcError", "build_pass_specs", "build_schedule",
    "decode_bytes", "decode_file", "deliver_first_pixels", "iter_receipts",
    "run_stream", "undo_filter", "unpack_samples",
    "write_rgba_png", "main",
]

__version__ = "1.0.0"
