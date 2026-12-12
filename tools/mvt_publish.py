#!/usr/bin/env python3
"""Local publish entry point for the DE-280 offline tile workbench.

Thin wrapper around :mod:`publishkit.cli` so the pipeline can be launched as
``python tools/mvt_publish.py verify`` from the repository root (or any cwd).
All real logic lives in the ``publishkit`` package.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from publishkit.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
