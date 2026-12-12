"""Bridge: run the standalone independent MVT grid regression from ``tests/``.

The authoritative, self-contained suite lives in ``regression/`` (see
``regression/README.md`` and ``bash regression/run.sh``).  This thin entry makes
sure a plain ``pytest tests/`` or the tox/coverage invocation also executes the
release gate instead of only the legacy unit tests.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from regression import engine  # noqa: E402
from regression.report import build_report, render_text  # noqa: E402


def test_independent_grid_regression_gate():
    results = engine.run_all()
    report = build_report(results)
    bad = [result for result in results if result.status != "PASS"]
    assert not bad, "\n" + render_text(report)
    assert report["summary"]["exit_code"] == 0
