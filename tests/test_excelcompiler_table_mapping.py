# -*- coding: UTF-8 -*-
#
# Copyright 2011-2019 by Dirk Gorissen, Stephen Rauch and Contributors
# All rights reserved.
# This file is part of the PyCel Library, Licensed under GPLv3 (the 'License')
# You may not use this work except in compliance with the License.
# You may obtain a copy of the Licence at:
#   https://www.gnu.org/licenses/gpl-3.0.en.html

"""Structured reference table mapping tests

The scenarios model two payroll workbooks whose template formulas still use
the table name ``Payroll`` while the physical salary tables live elsewhere
and use their own employee/team column names.
"""

import openpyxl
import pytest
from openpyxl.worksheet.table import Table

from pycel.excelcompiler import ExcelCompiler
from pycel.excelutil import (
    normalize_table_mappings,
    StructuredReferenceMappingError,
    validate_table_mappings,
)


def add_table(sheet, name, ref):
    sheet.add_table(Table(displayName=name, ref=ref))


def make_workbook_a(path):
    """East and West each map their own physical salary table"""
    wb = openpyxl.Workbook()
    east = wb.active
    east.title = 'East'
    east.append(['Employee', 'Team', 'Amount', 'Department'])
    east.append([1, 'A', 0, 'EastOps'])
    east.append([2, 'B', 0, 'EastOps'])
    east.append([3, 'C', 0, 'EastOps'])
    add_table(east, 'EastTemplate', 'A1:D4')
    for row in (2, 3, 4):
        east[f'C{row}'] = '=Payroll[@Amount]'
    east['E1'] = '=SUM(Payroll[Amount])'
    east['E2'] = '=Payroll[[#Headers],[Amount]]'
    east['E3'] = '=[@Department]'

    west = wb.create_sheet('West')
    west.append(['Employee', 'Team', 'Amount', 'Department'])
    west.append([1, 'A', 0, 'WestOps'])
    west.append([2, 'B', 0, 'WestOps'])
    west.append([3, 'C', 0, 'WestOps'])
    add_table(west, 'WestTemplate', 'A1:D4')
    for row in (2, 3, 4):
        west[f'C{row}'] = '=Payroll[@Amount]'
    west['E1'] = '=SUM(Payroll[Amount])'
    west['E2'] = '=Payroll[[#Headers],[Amount]]'
    west['E3'] = '=[@Department]'

    # physical tables are in a different sheet and a different row order
    east_src = wb.create_sheet('EastSalary')
    east_src.append(['Team', 'Amount', 'Employee'])
    east_src.append(['B', 200, 2])
    east_src.append(['A', 100, 1])
    east_src.append(['C', 300, 3])
    add_table(east_src, 'EastPay', 'A1:C4')

    west_src = wb.create_sheet('WestSalary')
    west_src.append(['EmpNo', 'Dept', 'Amount', 'Note'])
    # physical row 2 is employee 2, while template row 2 is employee 1;
    # a positional read would pick the wrong employee
    west_src.append([2, 'B', 222, 'w2'])
    west_src.append([1, 'A', 111, 'w1'])
    west_src.append([3, 'C', 333, 'w3'])
    add_table(west_src, 'WestPay', 'A1:D4')

    wb.save(path)
    return path


def make_workbook_b(path):
    """One workbook-level mapping shared by its only template sheet"""
    wb = openpyxl.Workbook()
    template = wb.active
    template.title = 'Template'
    template.append(['Employee', 'Team', 'Amount', 'Department'])
    template.append([4, 'D', 0, 'BOps'])
    template.append([5, 'E', 0, 'BOps'])
    template.append([6, 'F', 0, 'BOps'])
    add_table(template, 'BTemplate', 'A1:D4')
    for row in (2, 3, 4):
        template[f'E{row}'] = '=Payroll[@Amount]'
    template['F1'] = '=SUM(Payroll[Amount])'

    salary = wb.create_sheet('Salary')
    salary.append(['Employee', 'Team', 'Amount'])
    salary.append([6, 'F', 600])
    salary.append([4, 'D', 400])
    salary.append([5, 'E', 500])
    add_table(salary, 'OnlyPay', 'A1:C4')

    wb.save(path)
    return path


MAPPINGS_A = [
    dict(alias='Payroll', scope='East', target='EastPay',
         target_sheet='EastSalary', template_table='EastTemplate',
         template_sheet='East', template_keys=('Employee', 'Team'),
         target_keys=('Employee', 'Team')),
    dict(alias='Payroll', scope='West', target='WestPay',
         target_sheet='WestSalary', template_table='WestTemplate',
         template_sheet='West', template_keys=('Employee', 'Team'),
         target_keys=('EmpNo', 'Dept')),
]

MAPPINGS_B = {
    'Payroll': dict(target='OnlyPay', target_sheet='Salary',
                    template_table='BTemplate', template_sheet='Template',
                    template_keys=('Employee', 'Team'),
                    target_keys=('Employee', 'Team')),
}


@pytest.fixture
def payroll_a(tmpdir):
    return ExcelCompiler(make_workbook_a(str(tmpdir.join('payroll-a.xlsx'))),
                         table_mappings=MAPPINGS_A)


@pytest.fixture
def payroll_b(tmpdir):
    return ExcelCompiler(make_workbook_b(str(tmpdir.join('payroll-b.xlsx'))),
                         table_mappings=MAPPINGS_B)


def test_current_row_uses_composite_key_not_row_number(payroll_a):
    # default an explicit read of the template key cells to the cell map
    for address in ('West!A2', 'West!B2', 'West!A3', 'West!B3'):
        payroll_a.evaluate(address)

    # West template row 2 is employee 1/A; physical row 2 is employee 2/B
    assert 111 == payroll_a.evaluate('West!C2')
    assert 222 == payroll_a.evaluate('West!C3')
    assert 333 == payroll_a.evaluate('West!C4')

    # East has a different physical row order and column order
    assert 100 == payroll_a.evaluate('East!C2')
    assert 200 == payroll_a.evaluate('East!C3')
    assert 300 == payroll_a.evaluate('East!C4')


def test_whole_column_and_header_follow_physical_layout(payroll_a):
    assert 600 == payroll_a.evaluate('East!E1')
    assert 666 == payroll_a.evaluate('West!E1')
    assert 'Amount' == payroll_a.evaluate('East!E2')
    assert 'Amount' == payroll_a.evaluate('West!E2')


def test_unqualified_current_row_stays_on_template_table(payroll_a):
    assert 'EastOps' == payroll_a.evaluate('East!E3')
    assert 'WestOps' == payroll_a.evaluate('West!E3')


def test_display_text_keeps_payroll(payroll_a):
    cell = payroll_a.cell_map['East!C2'] if 'East!C2' in payroll_a.cell_map \
        else None
    payroll_a.evaluate('East!C2')
    cell = payroll_a.cell_map['East!C2']
    assert cell.formula.base_formula == '=Payroll[@Amount]'
    # audit can still see the original formula
    assert 'Payroll[@Amount]' in str(cell.formula)

    payroll_a.evaluate('East!E1')
    assert (payroll_a.cell_map['East!E1'].formula.base_formula ==
            '=SUM(Payroll[Amount])')


def test_workbook_level_mapping(payroll_b):
    assert 400 == payroll_b.evaluate('Template!E2')
    assert 500 == payroll_b.evaluate('Template!E3')
    assert 600 == payroll_b.evaluate('Template!E4')
    assert 1500 == payroll_b.evaluate('Template!F1')


def test_cache_and_dynamic_dependencies(payroll_a):
    # warm the template key cells and both current-row formulas
    for address in ('West!A2', 'West!B2', 'West!C2', 'West!E1'):
        payroll_a.evaluate(address)

    # make the old and the new detail amounts equal, so a value comparison
    # cannot hide whether the cell was recalculated
    payroll_a.set_value('WestSalary!C2', 222)
    payroll_a.set_value('WestSalary!C3', 222)
    payroll_a.evaluate('West!C2')

    # re-key West template row 2 from employee 1/A to employee 2/B
    payroll_a.set_value(['West!A2', 'West!B2'], [2, 'B'])
    payroll_a.evaluate('West!C2')
    assert 222 == payroll_a.evaluate('West!C2')

    # the formula now depends on the new physical detail row only
    edges = {str(cell.address) for cell, _ in
             payroll_a.dep_graph.in_edges(payroll_a.cell_map['West!C2'])}
    assert 'WestSalary!C2' in edges
    assert 'WestSalary!C3' not in edges

    # changing the old detail must neither recalculate nor read it
    payroll_a.eval_counts.clear()
    payroll_a.eval_traces['West!C2'] = []
    payroll_a.read_cells.clear()
    payroll_a.set_value('WestSalary!C3', 999)
    assert 222 == payroll_a.evaluate('West!C2')
    assert payroll_a.eval_counts['West!C2'] == 0
    assert 'WestSalary!C3' not in payroll_a.eval_traces['West!C2']

    # changing the new detail must recalculate and read exactly that row
    payroll_a.eval_counts.clear()
    payroll_a.eval_traces['West!C2'] = []
    payroll_a.read_cells.clear()
    payroll_a.set_value('WestSalary!C2', 777)
    assert 777 == payroll_a.evaluate('West!C2')
    assert payroll_a.eval_counts['West!C2'] == 1
    assert 'WestSalary!C2' in payroll_a.eval_traces['West!C2']
    assert 'WestSalary!C3' not in payroll_a.eval_traces['West!C2']

    # the whole-column formula reacts to both changes
    assert 999 + 333 + 777 == payroll_a.evaluate('West!E1')


def test_rekey_then_duplicate_then_restore(payroll_a):
    for address in ('West!A3', 'West!B3', 'West!C3',
                    'WestSalary!A2', 'WestSalary!B2',
                    'WestSalary!A3', 'WestSalary!B3'):
        payroll_a.evaluate(address)
    assert 222 == payroll_a.evaluate('West!C3')

    # duplicate the target key: template row 2/B now has two hits
    payroll_a.set_value(['WestSalary!A3', 'WestSalary!B3'], [2, 'B'])
    assert '#N/A' == payroll_a.evaluate('West!C3')
    reason = payroll_a.structured_ref_errors['West!C3']
    assert '2' in reason and 'WestPay' in reason

    # restore uniqueness using one bulk composite-key change
    payroll_a.set_value(['WestSalary!A3', 'WestSalary!B3'], [1, 'A'])
    assert 222 == payroll_a.evaluate('West!C3')
    assert 'West!C3' not in payroll_a.structured_ref_errors


def test_missing_template_row_match_is_local(payroll_a):
    for address in ('West!A2', 'West!B2', 'West!A4', 'West!B4',
                    'West!C2', 'West!C4'):
        payroll_a.evaluate(address)

    payroll_a.set_value('West!A4', 99)
    assert '#N/A' == payroll_a.evaluate('West!C4')
    reason = payroll_a.structured_ref_errors['West!C4']
    assert '99' in reason and 'WestPay' in reason

    # other template rows still calculate
    assert 111 == payroll_a.evaluate('West!C2')
    assert 222 == payroll_a.evaluate('West!C3')
    assert 666 == payroll_a.evaluate('West!E1')


def test_explicit_physical_table_name_keeps_old_semantics(payroll_a):
    payroll_a.evaluate('WestSalary!C2')
    assert 222 == payroll_a.evaluate('WestSalary!C2')
    # the physical table name resolves through the historical lookup
    table, sheet = payroll_a.excel.table('WestPay')
    assert 'WestSalary' == sheet


def test_unmapped_workbook_keeps_old_semantics(tmpdir):
    path = make_workbook_a(str(tmpdir.join('payroll-unmapped.xlsx')))
    compiler = ExcelCompiler(path)
    assert 0 == len(compiler.table_mappings)

    # unqualified reference still reads the physical template row
    assert 'WestOps' == compiler.evaluate('West!E3')
    # an unresolvable template name remains a per-cell #NAME? error
    assert '#NAME?' == compiler.evaluate('West!E1')
    assert '#NAME?' == compiler.evaluate('West!C2')


def test_mapping_round_trip_serialization(tmpdir):
    path = make_workbook_b(str(tmpdir.join('payroll-b-roundtrip.xlsx')))
    compiler = ExcelCompiler(path, table_mappings=MAPPINGS_B)
    for address in ('Template!E2', 'Template!E3', 'Template!E4',
                    'Template!F1'):
        compiler.evaluate(address)
    compiler.to_file(file_types=('json', ))
    loaded = ExcelCompiler.from_file(compiler.filename + '.json')

    assert loaded.table_mappings
    assert 400 == loaded.evaluate('Template!E2')
    assert 500 == loaded.evaluate('Template!E3')
    assert 600 == loaded.evaluate('Template!E4')
    assert 1500 == loaded.evaluate('Template!F1')

    # the audit trail keeps the original Payroll formulas after reload
    assert (loaded.cell_map['Template!E2'].formula.base_formula ==
            '=Payroll[@Amount]')
    assert (loaded.cell_map['Template!F1'].formula.base_formula ==
            '=SUM(Payroll[Amount])')
    assert (compiler.cell_map['Template!E2'].formula.base_formula ==
            '=Payroll[@Amount]')


def test_mapping_declaration_variants():
    by_sheet = normalize_table_mappings({
        'East': {'Payroll': 'EastPay'},
        'West': {'Payroll': dict(table='WestPay',
                                 keys=[('Employee', 'EmpNo'),
                                       ('Team', 'Dept')])},
    }, sheet_names=('East', 'West'))

    assert {(m.alias, m.scope, m.target_table) for m in by_sheet} == {
        ('Payroll', 'East', 'EastPay'),
        ('Payroll', 'West', 'WestPay'),
    }
    west = next(m for m in by_sheet if m.scope == 'West')
    assert west.template_keys == ('Employee', 'Team')
    assert west.target_keys == ('EmpNo', 'Dept')


def test_mapping_conflicts_report_table_and_scope():
    # the same alias and scope mapped to two different real tables
    with pytest.raises(StructuredReferenceMappingError) as exc:
        normalize_table_mappings([
            dict(alias='Payroll', scope='East', target='EastPay',
                 target_sheet='EastSalary'),
            dict(alias='Payroll', scope='East', target='WestPay',
                 target_sheet='WestSalary'),
        ])
    assert "'Payroll'" in str(exc.value) and "'East'" in str(exc.value)

    # an alias colliding with a real table in its scope
    mappings = normalize_table_mappings([
        dict(alias='Payroll', scope='Template', target='Other',
             target_sheet='OtherSheet'),
    ])
    with pytest.raises(StructuredReferenceMappingError) as exc:
        validate_table_mappings(
            mappings,
            {('payroll', 'Template'), ('other', 'OtherSheet')})
    message = str(exc.value)
    assert "'Payroll'" in message
    assert "'Template'" in message
    assert "table 'payroll' on sheet 'Template'" in message


def test_table_layout_snapshot_round_trip(payroll_a):
    snapshot = payroll_a.excel.table_layout_snapshot()
    assert any(key.startswith('westpay@') for key in snapshot)
    table = snapshot[[k for k in snapshot if k.startswith('westpay@')][0]]
    assert table['columns'] == ['EmpNo', 'Dept', 'Amount', 'Note']
    assert table['sheet_name'] == 'WestSalary'
