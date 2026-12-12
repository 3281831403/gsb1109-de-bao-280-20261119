"""Small resource measurement helpers for the incremental publish checks."""

from __future__ import annotations

import resource
import time
import tracemalloc
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass
class Measure:
    elapsed_s: float = 0.0
    tracemalloc_peak_kb: float = 0.0
    tracemalloc_current_kb: float = 0.0
    process_maxrss_kb: int = 0


@contextmanager
def measure():
    """Measure wall time, Python allocation peak and process RSS high-water.

    ``ru_maxrss`` is a process-wide high-water mark (KB on Linux); the
    tracemalloc peak is attributable to the wrapped block's Python allocations.
    """
    meter = Measure()
    tracemalloc.start()
    start = time.perf_counter()
    try:
        yield meter
    finally:
        meter.elapsed_s = time.perf_counter() - start
        current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        meter.tracemalloc_current_kb = round(current / 1024, 2)
        meter.tracemalloc_peak_kb = round(peak / 1024, 2)
        meter.process_maxrss_kb = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
