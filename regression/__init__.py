"""Independent release regression suite for mapbox-vector-tile grid conventions.

Run with one command from the repository root::

    python3 regression/run_regression.py

or via pytest::

    python3 -m pytest regression/ -v

The suite never uses the library decoder as its coordinate oracle; it re-reads
the serialized Protobuf artifact with :mod:`regression.mvt_wire`.
"""

__version__ = "1.0.0"
