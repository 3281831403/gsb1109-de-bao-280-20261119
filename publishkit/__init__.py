"""Local offline-map tile publishing and independent verification workbench.

Public entry points:

* ``python -m publishkit.cli publish``  – generate the deterministic sample
  tile pyramid (and the larger incremental scene);
* ``python -m publishkit.cli verify``   – run the full clause-by-clause
  verification with the independent reader and Pillow rendering;
* :mod:`publishkit.publisher`            – the publishing pipeline;
* :mod:`publishkit.independent_reader`   – the separate MVT reading end;
* :mod:`publishkit.render`              – real PNG rendering and pixel metrics;
* :mod:`publishkit.reconcile`            – dual-Y / identity / scope checks.
"""

__version__ = "1.0.0"

from publishkit.fixtures import build_perf_dataset, build_short_sample
from publishkit.grid import TileRef, TileScheme
from publishkit.independent_reader import ReadTile, read_tile_bytes, read_tile_file
from publishkit.publisher import TilePublisher

__all__ = [
    "TilePublisher",
    "TileRef",
    "TileScheme",
    "ReadTile",
    "read_tile_bytes",
    "read_tile_file",
    "build_short_sample",
    "build_perf_dataset",
    "__version__",
]
