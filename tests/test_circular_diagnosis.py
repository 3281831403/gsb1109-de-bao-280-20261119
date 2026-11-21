# -*- coding: UTF-8 -*-
#
# Copyright 2011-2019 by Dirk Gorissen, Stephen Rauch and Contributors
# All rights reserved.
# This file is part of the Pycel Library, Licensed under GPLv3 (the 'License')
# You may not use this work except in compliance with the License.
# You may obtain a copy of the Licence at:
#   https://www.gnu.org/licenses/gpl-3.0.en.html

import pytest
from openpyxl import Workbook

from pycel import AddressCell, ExcelCompiler
from pycel.circular import (
    MAX_ITERATIONS,
    TOLERANCE_REACHED,
    _within_tolerance,
    discover_loops,
    run_circular_diagnosis,
)

SHEET = 'S'
OUTPUTS = ['S!S1', 'S!S2', 'S!S3', 'S!S4']
ITERATIONS = 25
TOLERANCE = 0.01


def make_workbook(corrected=False):
    """Three loops plus four summary cells.

    loop-1 (B1, C1): convergent within the iteration cap.
    loop-2 (B2, C2): alternates between two values until the input correction.
    loop-3 (B3, C3): locally stable, but reads loop-2 through B2.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET

    ws['D1'] = 1
    ws['E1'] = 1 if corrected else 0
    ws['A1'] = 100
    ws['B1'] = '=A1+0.5*C1'
    ws['C1'] = '=B1+D1'

    ws['A2'] = 3
    ws['B2'] = '=IF(E1=1,0.5*(A2+C2),A2-C2)'
    ws['C2'] = '=B2'

    ws['A3'] = 10
    ws['B3'] = '=A3+0.1*C3'
    ws['C3'] = '=B3+B2'

    # summaries: loop-1 only, loop-3 (and loop-2), loops 1+2, no loop source
    ws['S1'] = '=B1'
    ws['S2'] = '=B3'
    ws['S3'] = '=B1+B2'
    ws['S4'] = 7

    wb.calculation.iterate = True
    wb.calculation.iterateCount = ITERATIONS
    wb.calculation.iterateDelta = TOLERANCE
    return wb


def make_compiler(corrected=False):
    return ExcelCompiler(excel=make_workbook(corrected), cycles=True)


def test_diagnosis_uses_workbook_iteration_settings():
    diagnosis = make_compiler().circular_diagnosis(OUTPUTS)
    assert diagnosis.iterations == ITERATIONS
    assert diagnosis.tolerance == TOLERANCE


def test_loop_membership():
    diagnosis = make_compiler().circular_diagnosis(OUTPUTS)
    assert [loop.members for loop in diagnosis.loops] == [
        ('S!B1', 'S!C1'),
        ('S!B2', 'S!C2'),
        ('S!B3', 'S!C3'),
    ]
    assert diagnosis.loop('loop-1').members == ('S!B1', 'S!C1')


def test_stop_status_and_iteration_count():
    diagnosis = make_compiler().circular_diagnosis(OUTPUTS)
    assert diagnosis.stop_reason == MAX_ITERATIONS
    assert diagnosis.iterations_run == ITERATIONS

    corrected = make_compiler(corrected=True).circular_diagnosis(OUTPUTS)
    assert corrected.stop_reason == TOLERANCE_REACHED
    assert corrected.iterations_run < ITERATIONS


def test_local_stability_distinct_from_convergence():
    diagnosis = make_compiler().circular_diagnosis(OUTPUTS)
    loop1, loop2, loop3 = diagnosis.loops

    assert loop1.local_stable and loop1.converged
    assert not loop2.local_stable and not loop2.converged
    assert loop3.local_stable and not loop3.converged

    assert loop1.upstream == ()
    assert loop2.upstream == ()
    assert loop3.upstream == ('loop-2',)
    assert diagnosis.unconverged_loops == ('loop-2', 'loop-3')

    assert loop1.first_settled_iteration is not None
    assert loop2.first_settled_iteration is None
    assert loop3.first_settled_iteration is None


def test_summary_sources_and_attribution():
    diagnosis = make_compiler().circular_diagnosis(OUTPUTS)
    assert diagnosis.sources == {
        'S!S1': ('loop-1',),
        'S!S2': ('loop-2', 'loop-3'),
        'S!S3': ('loop-1', 'loop-2'),
        'S!S4': (),
    }
    assert diagnosis.unconverged_sources == {
        'S!S1': (),
        'S!S2': ('loop-2', 'loop-3'),
        'S!S3': ('loop-2',),
        'S!S4': (),
    }


def test_summary_without_loop_source_keeps_value():
    diagnosis = make_compiler().circular_diagnosis(OUTPUTS)
    assert diagnosis.sources['S!S4'] == ()
    assert diagnosis.unconverged_sources['S!S4'] == ()
    assert diagnosis.values['S!S4'] == 7


def test_two_instances_agree_with_swapped_output_order():
    first = make_compiler().circular_diagnosis(OUTPUTS)
    second = make_compiler().circular_diagnosis(list(reversed(OUTPUTS)))

    assert [loop.members for loop in first.loops] == \
        [loop.members for loop in second.loops]
    assert first.sources == second.sources
    assert first.unconverged_sources == second.unconverged_sources
    assert first.stop_reason == second.stop_reason

    # reported values are independent of the output request order
    assert all(first.values[address] == second.values[address]
               for address in OUTPUTS)


def test_input_correction_clears_unconverged_reports():
    compiler = make_compiler()
    before = compiler.circular_diagnosis(OUTPUTS)
    assert before.stop_reason == MAX_ITERATIONS
    assert before.unconverged_loops == ('loop-2', 'loop-3')

    compiler.set_value('S!E1', 1)
    after = compiler.circular_diagnosis(OUTPUTS)

    assert after.stop_reason == TOLERANCE_REACHED
    assert after.unconverged_loops == ()
    assert all(loop.converged for loop in after.loops)
    assert all(not sources for sources in after.unconverged_sources.values())
    assert after.loop('loop-2').first_settled_iteration is not None
    assert after.loop('loop-3').first_settled_iteration is not None


def test_diagnosis_values_match_plain_iterative_evaluate():
    reference = make_compiler()
    expected = reference.evaluate(OUTPUTS)

    diagnosed = make_compiler().circular_diagnosis(OUTPUTS)
    assert tuple(diagnosed.values[address] for address in OUTPUTS) == \
        tuple(expected)


def test_diagnosis_does_not_disturb_later_evaluation():
    compiler = make_compiler()
    compiler.circular_diagnosis(OUTPUTS)

    # probes restore every cell, so stable summaries stay usable
    assert compiler.evaluate('S!S1') == pytest.approx(201.0, abs=TOLERANCE)
    assert compiler.evaluate('S!S4') == 7


def test_single_address_as_string_accepted():
    compiler = make_compiler()
    plain_value = compiler.evaluate('S!S1')

    diagnosis = make_compiler().circular_diagnosis('S!S1')
    assert tuple(diagnosis.values) == ('S!S1',)
    assert diagnosis.values['S!S1'] == pytest.approx(plain_value, abs=TOLERANCE)
    assert diagnosis.values['S!S1'] == pytest.approx(201.0, abs=TOLERANCE)


def test_module_entry_accepts_single_string():
    compiler = make_compiler()
    diagnosis = run_circular_diagnosis(
        compiler, 'S!S1', ITERATIONS, TOLERANCE)
    assert tuple(diagnosis.values) == ('S!S1',)
    assert diagnosis.values['S!S1'] == pytest.approx(201.0, abs=TOLERANCE)


def test_address_objects_and_bare_addresses_accepted():
    compiler = make_compiler()
    diagnosis = compiler.circular_diagnosis([AddressCell('S1', sheet=SHEET)])
    assert tuple(diagnosis.values) == ('S!S1',)

    bare = make_compiler().circular_diagnosis('S1')
    assert bare.values['S!S1'] == pytest.approx(
        diagnosis.values['S!S1'], abs=TOLERANCE)


def test_iteration_arguments_can_be_overridden():
    compiler = make_compiler()
    diagnosis = compiler.circular_diagnosis(
        OUTPUTS, iterations=5, tolerance=1e-100)
    assert diagnosis.iterations == 5
    assert diagnosis.tolerance == 1e-100
    assert diagnosis.iterations_run == 5
    assert diagnosis.stop_reason == MAX_ITERATIONS


def test_circular_diagnosis_requires_iterative_compiler():
    compiler = ExcelCompiler(excel=make_workbook(), cycles=False)
    with pytest.raises(ValueError):
        compiler.circular_diagnosis(OUTPUTS)


def test_discover_loops_finds_self_referencing_cell():
    wb = Workbook()
    ws = wb.active
    ws['A1'] = 1
    ws['B1'] = '=IF(A1=0,0,B1+1)'
    wb.calculation.iterate = True
    wb.calculation.iterateCount = ITERATIONS
    wb.calculation.iterateDelta = TOLERANCE

    compiler = ExcelCompiler(excel=wb, cycles=True)
    compiler.evaluate('B1', iterations=1)
    loops = discover_loops(compiler.dep_graph)
    assert len(loops) == 1
    assert [cell.address.address for cell in loops[0]] == ['Sheet!B1']


def test_without_any_loop_reports_no_sources():
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET
    ws['A1'] = 2
    ws['B1'] = '=A1*10'
    ws['C1'] = '=B1+1'
    wb.calculation.iterate = True
    wb.calculation.iterateCount = ITERATIONS
    wb.calculation.iterateDelta = TOLERANCE

    compiler = ExcelCompiler(excel=wb, cycles=True)
    plain = compiler.evaluate(['S!B1', 'S!C1'])

    diagnosis = ExcelCompiler(
        excel=wb, cycles=True).circular_diagnosis(['S!B1', 'S!C1'])
    assert diagnosis.loops == ()
    assert diagnosis.unconverged_loops == ()
    assert diagnosis.stop_reason == TOLERANCE_REACHED
    assert diagnosis.values == {'S!B1': plain[0], 'S!C1': plain[1]}
    assert all(not sources for sources in diagnosis.sources.values())


def test_within_tolerance_handles_non_numbers():
    assert _within_tolerance(None, None, TOLERANCE)
    assert not _within_tolerance('a', 'b', TOLERANCE)
    assert _within_tolerance(1.0, 1.005, TOLERANCE)
    assert not _within_tolerance(1.0, 1.02, TOLERANCE)
