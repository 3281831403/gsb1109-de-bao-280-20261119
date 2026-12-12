"""Granular tests for the DE-280 canonical publish-scene contract."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from regression import de280_scene as D  # noqa: E402
from regression.engine import run_all  # noqa: E402
from regression.report import build_report, render_text  # noqa: E402


def test_de280_contract_check_is_green():
    result = D.run_de280_publish_contract()
    assert result.status == "PASS", render_text(build_report([result]))
    fail = [f for f in result.findings if f.severity == "FAIL"]
    assert fail == []


def test_de280_ledger_pins_coarse_vs_fine_degeneration():
    ledger = D.degeneration_ledger()
    # Coarse level collapses the narrow lake and thin sliver; the source-zero
    # collinear island is zero at every level.
    assert ledger["coarse_z1_e256:coast-main:lake-small"]["area2"] == 0
    assert ledger["coarse_z1_e256:island-sliver:outer"]["area2"] == 0
    assert ledger["coarse_z1_e256:island-zero:line"]["area2"] == 0
    assert ledger["fine_z2_e1024:island-zero:line"]["area2"] == 0
    # Fine level restores real area for lake and sliver.
    assert ledger["fine_z2_e1024:coast-main:lake-small"]["area2"] == 512
    assert ledger["fine_z2_e1024:island-sliver:outer"]["area2"] == 2304
    assert ledger["fine_z2_e1024:island-pin:outer"]["area2"] == 8192


def test_de280_seam_global_grid_coincides_at_both_levels():
    result = D.run_de280_publish_contract()
    assert result.status == "PASS"
    seams = {s["level"]: s for s in result.observations["seams"]}
    assert seams["coarse"]["global_seam_left"] == seams["coarse"]["global_seam_right"] == (256, 320)
    assert seams["fine"]["global_seam_left"] == seams["fine"]["global_seam_right"] == (2048, 2560)


def test_de280_cross_entry_convergence_and_double_flip_triage():
    result = D.run_de280_publish_contract()
    assert result.status == "PASS"
    ce = result.observations["cross_entry"]
    # Correct stored Y (E - local Y-up v): [160,160,32,32,64,64,32,32]
    assert ce["correct_stored_y"] == [160, 160, 32, 32, 64, 64, 32, 32]
    # The mis-attributed double reflection collapses back to local Y-up v.
    assert ce["double_flip_y"] == [96, 96, 224, 224, 192, 192, 224, 224]
    assert ce["triage_class"] == "CONFIG_ATTRIBUTION"


def test_de280_check_included_in_full_gate():
    results = run_all()
    ids = {r.case_id for r in results}
    assert "de280-publish-cross-entry-seam" in ids
    report = build_report(results)
    assert report["summary"]["exit_code"] == 0, "\n" + render_text(report)
