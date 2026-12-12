"""Mutation tests: every described fault class must be caught by the regression.

These tests inject temporary in-process faults (source tree untouched) and assert
that the engine reports FAIL with a localized class.  They are the proof that
the suite is not a tautology that only passes on the current bytes.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from regression import mutation  # noqa: E402
from regression.report import build_report, render_text  # noqa: E402


def test_every_injected_mutant_is_detected():
    battery = mutation.run_mutation_battery()
    assert len(battery) == 5
    escaped = [item for item in battery if not item["detected"]]
    matrix = mutation.render_mutation_matrix(battery)
    assert not escaped, "\n" + matrix


def test_mutation_matrix_is_stable_and_classified():
    battery = mutation.run_mutation_battery()
    by_id = {item["mutant"]: item for item in battery}
    # Axis mutants are triaged as configuration/coordinate failures; rounding
    # and degeneracy mutants must surface as real artifact-coordinate failures.
    assert by_id["M3-rounding-half-up"]["detected"]
    assert "ARTIFACT_COORD" in by_id["M3-rounding-half-up"]["classes"]
    assert by_id["M5-collapsed-line-retained"]["detected"]
    assert "ARTIFACT_COORD" in by_id["M5-collapsed-line-retained"]["classes"]
    assert by_id["M4-per-layer-extent-misattribution"]["detected"]
    assert "CONFIG_ATTRIBUTION" in by_id["M4-per-layer-extent-misattribution"]["classes"]
    # Running the normal gate after the battery (patches restored) is green.
    from regression import engine

    results = engine.run_all()
    report = build_report(results)
    assert report["summary"]["exit_code"] == 0, "\n" + render_text(report)
