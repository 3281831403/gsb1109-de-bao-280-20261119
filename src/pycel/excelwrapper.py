# -*- coding: UTF-8 -*-
#
# Copyright 2011-2019 by Dirk Gorissen, Stephen Rauch and Contributors
# All rights reserved.
# This file is part of the Pycel Library, Licensed under GPLv3 (the 'License')
# You may not use this work except in compliance with the License.
# You may obtain a copy of the Licence at:
#   https://www.gnu.org/licenses/gpl-3.0.en.html

"""
    ExcelOpxWrapper : Can be run anywhere but only with post 2010 Excel formats
    ExcelOpxWrapperNoData  :
        Can be initialized with a instance of an OpenPyXl workbook
"""

import abc
import collections
import os
from unittest import mock

from openpyxl import load_workbook, Workbook
from openpyxl.cell.cell import Cell, MergedCell
from openpyxl.formula.translate import Translator
from openpyxl.utils import get_column_letter

from pycel.excelutil import (
    AddressCell,
    AddressRange,
    flatten,
    is_address,
    normalize_table_mappings,
    StructuredReferenceMappingError,
    validate_table_mappings,
    _key_column_indices,
)

ARRAY_FORMULA_NAME = '=CSE_INDEX'
ARRAY_FORMULA_FORMAT = '{}(%s,%s,%s,%s,%s)'.format(ARRAY_FORMULA_NAME)


def _table_bounds(table):
    from openpyxl.utils import range_boundaries
    return range_boundaries(table.ref)


class _TableMappingMixin:
    """Structured reference table mapping / resolution helpers"""

    _layout_value = None
    _layout_tables = None
    workbook = None

    def set_table_mappings(self, table_mappings, validate=False):
        """Install explicit structured-reference table mappings

        The mappings replace the template table name written in the formulas
        (for example ``Payroll``) with the physical table for a scope.  Scopes
        are worksheet names; ``None`` is the workbook-wide default.
        """
        if self.workbook is not None:
            sheet_names = tuple(self.workbook.sheetnames)
        else:
            sheet_names = ()
        self.table_mappings = normalize_table_mappings(
            table_mappings, sheet_names=sheet_names)
        self._table_mapping_index = {
            mapping.key: mapping for mapping in self.table_mappings}
        self._table_layouts = {}
        if validate:
            self.validate_table_mappings()
        return self.table_mappings

    def validate_table_mappings(self):
        """Check mappings against the real tables (table + scope in errors)"""
        real = {
            (table.name.lower(), table.sheet_name)
            for table in self._real_tables().values()}
        validate_table_mappings(self.table_mappings, real)
        return True

    def table_mapping(self, table_name, sheet=''):
        """Find the mapping for a table name used on a sheet

        Workbook mappings are the fallback for sheets without a mapping.
        """
        name = str(table_name).lower()
        sheet_key = sheet or None
        return (self._table_mapping_index.get((name, sheet_key)) or
                self._table_mapping_index.get((name, None)))

    def table_names(self):
        """All alias and physical table names known to the workbook"""
        names = {key[0] for key in self._table_mapping_index}
        if self.workbook is not None:
            names.update(
                table.name.lower()
                for ws in self.workbook
                for table in self._worksheet_tables(ws))
        return names

    def table_layout_snapshot(self):
        """Serialize enough table layout to reload a compiled workbook"""
        snapshot = {}
        for (name, sheet), table in self._real_tables().items():
            snapshot[f'{name}@{sheet}'] = dict(
                name=table.name, ref=table.ref, sheet_name=table.sheet_name,
                columns=list(table.columns), min_col=table.min_col,
                max_col=table.max_col, min_row=table.min_row,
                max_row=table.max_row, header_rows=table.header_rows,
                totals_rows=table.totals_rows)
        return snapshot

    def restore_table_layout_snapshot(self, snapshot, cell_map):
        """Serve table layouts from a serialized snapshot with cell values"""
        PhysicalTable = collections.namedtuple(
            'PhysicalTable',
            'name ref sheet_name columns min_col max_col min_row max_row '
            'header_rows totals_rows')

        def table_value(sheet_name, col_idx, row):
            address = f'{sheet_name}!{get_column_letter(col_idx)}{row}'
            a_cell = cell_map.get(address)
            return a_cell.value if a_cell is not None else None

        self._layout_tables = {
            key: PhysicalTable(
                **{k: (tuple(v) if k == 'columns' else v)
                   for k, v in data.items()})
            for key, data in (snapshot or {}).items()
        }
        self._layout_value = table_value

    def _real_tables(self):
        if getattr(self, '_layout_tables', None) is not None:
            return dict(self._layout_tables)
        if self.workbook is None:
            return {}
        real = {}
        for ws in self.workbook:
            for table in self._worksheet_tables(ws):
                real[(table.name.lower(), ws.title)] = \
                    self._table_of(table, ws.title)
        return real

    def _table_of(self, table, sheet_name):
        columns = tuple(c.name for c in table.tableColumns)
        header_rows = table.headerRowCount if table.headerRowCount else 0
        totals_rows = table.totalsRowCount if table.totalsRowCount else 0
        min_col, min_row, max_col, max_row = _table_bounds(table)
        return collections.namedtuple(
            'PhysicalTable',
            'name ref sheet_name columns min_col max_col min_row max_row '
            'header_rows totals_rows')(
            name=table.name,
            ref=table.ref,
            sheet_name=sheet_name,
            columns=columns,
            min_col=min_col,
            max_col=max_col,
            min_row=min_row,
            max_row=max_row,
            header_rows=header_rows,
            totals_rows=totals_rows)

    def resolve_table(self, table_name, sheet='', target_sheet=None,
                      mapping=None):
        """Resolve a structured reference table name to a physical table

        :param table_name: name written in the formula
        :param sheet: worksheet holding the formula (the scope)
        :param target_sheet: optional sheet hint for the physical table
        :param mapping: the StructuredReferenceMapping instance to use
        :return: (physical_table, sheet_name, mapping)
        """
        if mapping is None:
            mapping = self.table_mapping(table_name, sheet)

        if mapping is not None:
            real = self._real_tables()
            candidates = [
                ((table.name.lower(), table.sheet_name), table)
                for table in real.values()
                if table.name.lower() == mapping.target_table.lower() and
                (mapping.target_sheet is None or
                 table.sheet_name == mapping.target_sheet)
            ]
            if target_sheet:
                hinted = [c for c in candidates if c[0][1] == target_sheet]
                if hinted:
                    candidates = hinted

            if not candidates:
                raise StructuredReferenceMappingError(
                    f"Mapping {mapping.display} does not resolve to a table "
                    f"in the workbook")

            if len(candidates) > 1:
                tables = ', '.join(sorted(
                    f"{t.name!r} on {key[1]!r}" for key, t in candidates))
                raise StructuredReferenceMappingError(
                    f"Mapping {mapping.display} is ambiguous: {tables}")

            return candidates[0][1], candidates[0][0][1], mapping

        # no mapping: keep the original, case-insensitive table lookup
        table, sheet_name = self._historical_table(table_name)
        if table is None:
            return None, None, None
        return self._table_of(table, sheet_name), sheet_name, None

    def _historical_table(self, table_name):
        return self.table(table_name, use_mapping=False)

    def _table_value(self, sheet_name, col_idx, row):
        if self._layout_value is not None:
            return self._layout_value(sheet_name, col_idx, row)
        return self.workbook[sheet_name].cell(row=row, column=col_idx).value

    def table_current_row(self, table_name, sheet, row, keys=None,
                          target_keys=None, target_sheet=None,
                          value_getter=None):
        """Find the physical detail row for the template row at `row`

        Matching is done with the composite (employee, team) key declared by
        the table mapping, never by the row number inside the template sheet.

        :param value_getter: optional callable (sheet_name, col_idx, row)
            used instead of the openpyxl workbook, so compiler set_value
            changes participate in the lookup.
        :return: (AddressCell or None, reason or None).  The address is the
            physical current row in the target table, or the template row
            itself when the table is not mapped.
        """
        table, sheet_name, mapping = self.resolve_table(
            table_name, sheet=sheet, target_sheet=target_sheet)

        if table is None:
            return None, f'table {table_name!r} not found'

        def value_at(a_sheet, col_idx, a_row):
            if value_getter is not None:
                return value_getter(a_sheet, col_idx, a_row)
            return self._table_value(a_sheet, col_idx, a_row)

        if mapping is None:
            # keep the original, physical-row semantics
            return AddressCell((table.min_col, row, table.min_col, row),
                               sheet=table.sheet_name), None

        template_keys = keys or mapping.template_keys
        target_keys = target_keys or mapping.target_keys
        if not template_keys or not target_keys:
            return None, (
                f'no key columns declared for mapping {mapping.display}')

        template_sheet = mapping.template_sheet or sheet
        if mapping.template_table:
            template_table = self._physical_table(
                mapping.template_table, template_sheet)
            if template_table is None:
                return None, (
                    f'template table {mapping.template_table!r} not found on '
                    f'sheet {template_sheet!r}')
            template_columns = template_table.columns
            template_min_col = template_table.min_col
        else:
            template_table = self._physical_table_at(template_sheet, row)
            if template_table is None:
                return None, (
                    f'template table for row {row} not found on sheet '
                    f'{template_sheet!r}')
            template_columns = template_table.columns
            template_min_col = template_table.min_col

        template_indices = _key_column_indices(template_columns, template_keys)
        target_indices = _key_column_indices(table.columns, target_keys)
        if template_indices is None:
            return None, (
                f'template key column(s) {template_keys!r} not found in '
                f'{template_columns!r}')
        if target_indices is None:
            return None, (
                f'target key column(s) {target_keys!r} not found in '
                f'{table.columns!r}')

        wanted = tuple(
            value_at(template_sheet, template_min_col + index, row)
            for index in template_indices)

        data_min_row = table.min_row + table.header_rows
        data_max_row = table.max_row - table.totals_rows

        matches = []
        for data_row in range(data_min_row, data_max_row + 1):
            values = tuple(
                value_at(table.sheet_name, table.min_col + index, data_row)
                for index in target_indices)
            if values == wanted:
                matches.append(data_row)

        if len(matches) == 1:
            return AddressCell(
                (table.min_col, matches[0], table.min_col, matches[0]),
                sheet=table.sheet_name), None

        key_desc = dict(zip(template_keys, wanted))
        if not matches:
            return None, (
                f'no {table.name!r} row on sheet {table.sheet_name!r} '
                f'matches {key_desc}')
        return None, (
            f'{len(matches)} {table.name!r} rows on sheet '
            f'{table.sheet_name!r} match {key_desc}: rows {matches}')

    def _physical_table(self, table_name, sheet=''):
        real = self._real_tables()
        key = (str(table_name).lower(), sheet)
        if key in real:
            return real[key]
        matches = [t for t in real.values()
                   if t.name.lower() == str(table_name).lower() and
                   (not sheet or t.sheet_name == sheet)]
        if len(matches) > 1:
            matches = [t for t in matches if t.sheet_name == sheet]
        return matches[0] if len(matches) == 1 else None

    def _physical_table_at(self, sheet, row):
        for key, table in self._real_tables().items():
            if key[1] == sheet and table.min_row <= row <= table.max_row:
                return table
        return None

    def table_current_row_key_cells(self, table_name, sheet, row, keys=None,
                                    target_sheet=None):
        """Return (template key cells, candidate target key cells)"""
        table, sheet_name, mapping = self.resolve_table(
            table_name, sheet=sheet, target_sheet=target_sheet)
        if table is None or mapping is None:
            return tuple(), tuple()

        template_keys = keys or mapping.template_keys
        if not template_keys:
            return tuple(), tuple()

        template_sheet = mapping.template_sheet or sheet
        if mapping.template_table:
            template_table = self._physical_table(
                mapping.template_table, template_sheet)
        else:
            template_table = self._physical_table_at(template_sheet, row)
        if template_table is None:
            return tuple(), tuple()

        template_indices = _key_column_indices(
            template_table.columns, template_keys)
        if template_indices is None:
            return tuple(), tuple()

        template_cells = tuple(
            AddressCell((template_table.min_col + index, row,
                         template_table.min_col + index, row),
                        sheet=template_sheet)
            for index in template_indices)

        target_indices = _key_column_indices(table.columns,
                                             mapping.target_keys or ())
        if target_indices is None:
            return template_cells, tuple()

        data_min_row = table.min_row + table.header_rows
        data_max_row = table.max_row - table.totals_rows
        target_cells = tuple(
            AddressCell((table.min_col + index, data_row,
                         table.min_col + index, data_row),
                        sheet=table.sheet_name)
            for index in target_indices
            for data_row in range(data_min_row, data_max_row + 1))

        return template_cells, target_cells


class ExcelWrapper:
    __metaclass__ = abc.ABCMeta

    RangeData = collections.namedtuple('RangeData', 'address formula values')

    @abc.abstractmethod
    def get_range(self, address):
        """"""

    @abc.abstractmethod
    def get_used_range(self):
        """"""

    @abc.abstractmethod
    def get_active_sheet_name(self):
        """"""

    def get_formula_from_range(self, address):
        if not is_address(address):
            address = AddressRange(address)
        result = self.get_range(address)
        if isinstance(address, AddressCell):
            return result.formula if result.formula.startswith("=") else None
        else:
            return tuple(tuple(
                self.get_formula_from_range(a) for a in row
            ) for row in result.resolve_range)

    def get_formula_or_value(self, address):
        if not is_address(address):
            address = AddressRange(address)
        result = self.get_range(address)
        if isinstance(address, AddressCell):
            return result.formula or result.values
        else:
            return tuple(tuple(
                self.get_formula_or_value(a) for a in row
            ) for row in result.resolve_range)


class _OpxRange(ExcelWrapper.RangeData):
    """ Excel range wrapper that distributes reduced api used by compiler
        (Formula & Value)
    """
    def __new__(cls, cells, cells_dataonly, address):
        formula = None
        value = cells[0][0].value
        if isinstance(value, str) and value.startswith(ARRAY_FORMULA_NAME):
            # if this range refers to a CSE Array Formula, get the formula
            front, *args = cells[0][0].value[:-1].rsplit(',', 4)

            # if this range corresponds to the top left of a CSE Array formula
            if (args[0] == args[1] == '1') and all(
                    c.value and c.value.startswith(front)
                    for c in flatten(cells)):
                # apply formula to the range
                formula = '={%s}' % front[len(ARRAY_FORMULA_NAME) + 1:]
        else:
            formula = tuple(tuple(cls.cell_to_formula(cell) for cell in row)
                            for row in cells)

        values = tuple(tuple(cell.value for cell in row)
                       for row in cells_dataonly)
        return ExcelWrapper.RangeData.__new__(cls, address, formula, values)

    @classmethod
    def cell_to_formula(cls, cell):
        if cell.value is None:
            return ''
        else:
            formula = str(cell.value)
            if not formula.startswith('='):
                return ''

            elif formula.startswith('={') and formula[-1] == '}':
                # This is not in a CSE Array Context
                return f'=index({formula[1:]},1,1)'

            elif formula.startswith(ARRAY_FORMULA_NAME):
                # These are CSE Array formulas as encoded from sheet
                params = formula[len(ARRAY_FORMULA_NAME) + 1:-1].rsplit(',', 4)
                start_row = cell.row - int(params[1]) + 1
                start_col_idx = cell.col_idx - int(params[2]) + 1
                end_row = start_row + int(params[3]) - 1
                end_col_idx = start_col_idx + int(params[4]) - 1
                cse_range = AddressRange(
                    (start_col_idx, start_row, end_col_idx, end_row),
                    sheet=cell.parent.title)
                return f'=index({cse_range.quoted_address},{params[1]},{params[2]})'
            else:
                return formula

    @property
    def resolve_range(self):
        return AddressRange(
            (self.address.start.col_idx,
             self.address.start.row,
             self.address.start.col_idx + len(self.values[0]) - 1,
             self.address.start.row + len(self.values) - 1),
            sheet=self.address.sheet
        ).resolve_range


class _OpxCell(_OpxRange):
    """ Excel cell wrapper that distributes reduced api used by compiler
        (Formula & Value)
    """
    def __new__(cls, cell, cell_dataonly, address):
        assert isinstance(address, AddressCell)
        return ExcelWrapper.RangeData.__new__(
            cls, address, cls.cell_to_formula(cell), cell_dataonly.value)


class ExcelOpxWrapper(_TableMappingMixin, ExcelWrapper):
    """ OpenPyXl implementation for ExcelWrapper interface """

    CfRule = collections.namedtuple(
        'CfRule', 'formula priority dxf_id dxf stop_if_true')

    def __init__(self, filename, app=None, table_mappings=None):
        super(ExcelWrapper, self).__init__()

        self.filename = os.path.abspath(filename)
        self._defined_names = None
        self._tables = None
        self._table_refs = {}
        self.workbook = None
        self.workbook_dataonly = None
        self._max_col_row = {}
        self.table_mappings = tuple()
        self._table_mapping_index = {}
        self._table_layouts = {}
        self._layout_tables = None
        self._layout_value = None
        self.set_table_mappings(table_mappings)

    def max_col_row(self, sheet):
        if sheet not in self._max_col_row:
            worksheet = self.workbook[sheet]
            self._max_col_row[sheet] = worksheet.max_column, worksheet.max_row
        return self._max_col_row[sheet]

    @property
    def defined_names(self):
        if self.workbook is not None and self._defined_names is None:
            self._defined_names = {}
            source = self.workbook.defined_names
            if hasattr(source, 'definedName'):
                names = source.definedName
            else:
                names = source.values()

            for d_name in names:
                destinations = [
                    (alias, wksht) for wksht, alias in d_name.destinations
                    if wksht in self.workbook]
                if len(destinations):
                    self._defined_names[str(d_name.name)] = destinations
        return self._defined_names

    def table(self, table_name, sheet='', use_mapping=True):
        """ Return the table and the sheet it was found on

        With ``use_mapping`` an alias (``Payroll``) in a sheet scope that
        has an explicit mapping resolves to that workbook's physical table.
        Otherwise the historical workbook name lookup is used.
        """
        if use_mapping and self._table_mapping_index:
            mapping = self.table_mapping(table_name, sheet)
            if mapping is not None:
                table, sheet_name, _ = self.resolve_table(
                    table_name, sheet=sheet, mapping=mapping)
                if table is None:
                    return None, None
                return table, sheet_name

        # table names are case insensitive
        if self._tables is None:
            TableAndSheet = collections.namedtuple(
                'TableAndSheet', 'table, sheet_name')
            self._tables = {
                t.name.lower(): TableAndSheet(t, ws.title)
                for ws in self.workbook for t in self._worksheet_tables(ws)}
            self._tables[None] = TableAndSheet(None, None)
        return self._tables.get(
            str(table_name).lower(), self._tables[None])

    def table_name_containing(self, address):
        """ Return the table name containing the address given """
        address = AddressCell(address)
        if address not in self._table_refs:
            for t in self._worksheet_tables(self.workbook[address.sheet]):
                if address in AddressRange(t.ref):
                    self._table_refs[address] = t.name.lower()
                    break
            else:
                # an unqualified current-row reference may sit just outside
                # the table columns but on one of its data rows
                for t in self._worksheet_tables(self.workbook[address.sheet]):
                    min_col, min_row, max_col, max_row = _table_bounds(t)
                    if min_row < address.row <= max_row:
                        self._table_refs[address] = t.name.lower()
                        break

        return self._table_refs.get(address)

    def _worksheet_tables(self, ws):  # pragma: no cover
        """::HACK:: workaround for unsupported tables access in openpyxl < 3.0.4"""
        try:
            return ws.tables.values()
        except AttributeError:
            # hack for openpyxl versions < 3.0.4
            return ws._tables

    def conditional_format(self, address):
        """ Return the conditional formats applicable for this cell """
        address = AddressCell(address)
        all_formats = self.workbook[address.sheet].conditional_formatting
        formats = (cf for cf in all_formats if address.coordinate in cf)
        rules = []
        for cf in formats:
            first_range = next(iter(cf.cells.ranges))
            origin = AddressRange(first_range.coord).start
            row_offset = address.row - origin.row
            col_offset = address.col_idx - origin.col_idx
            for rule in cf.rules:
                if rule.formula:
                    trans = Translator(f'={rule.formula[0]}', origin.coordinate)
                    formula = trans.translate_formula(
                        row_delta=row_offset, col_delta=col_offset)
                    rules.append(self.CfRule(
                        formula=formula,
                        priority=rule.priority,
                        dxf_id=rule.dxfId,
                        dxf=rule.dxf,
                        stop_if_true=rule.stopIfTrue,
                    ))
        return sorted(rules, key=lambda x: x.priority)

    def load(self):
        # work around type coercion to datetime that causes some issues
        with mock.patch('openpyxl.worksheet._reader.from_excel',
                        self.from_excel):
            self.workbook = load_workbook(self.filename)
            self.workbook_dataonly = load_workbook(
                self.filename, data_only=True)
        self.load_array_formulas()

    def load_array_formulas(self):
        # expand array formulas
        for ws in self.workbook:
            if not hasattr(ws, 'array_formulae'):  # pragma: no cover
                # array_formulae was introduced in openpyxl 3.0.8 & removed in 3.0.9
                # https://foss.heptapod.net/openpyxl/openpyxl/-/
                #   commit/b71b6ba667e9fcf8de3f899382d446626e55970c
                # ... evidently will be coming back in 3.1
                # https://openpyxl.readthedocs.io/en/stable/changes.html
                self.old_load_array_formulas()
                return

            for address, ref_addr in ws.array_formulae.items():  # pragma: no cover
                # get the reference address for the array formula
                ref_addr = AddressRange(ref_addr)
                if not isinstance(ref_addr, AddressRange):
                    ref_addr = AddressRange(ref_addr)

                if isinstance(ref_addr, AddressRange):
                    formula = ws[address].value
                    for i, row in enumerate(ref_addr.rows, start=1):
                        for j, addr in enumerate(row, start=1):
                            ws[addr.coordinate] = ARRAY_FORMULA_FORMAT % (
                                formula.text[1:], i, j, *ref_addr.size)
                else:
                    # ::TODO:: At some point consider dropping support for openpyxl < 3.0.8
                    # This has the effect of replacing the ArrayFormula object with just the
                    # formula text. This matches the openpyxl < 3.0.8 behavior, at some point
                    # consider using the new behavior.
                    ws[ref_addr.coordinate] = ws[ref_addr.coordinate].value.text

            # compatibility for workbooks that still set legacy
            # worksheet.formula_attributes directly
            for address, props in getattr(ws, 'formula_attributes', {}).items():
                if address in ws.array_formulae or props.get('t') != 'array':
                    continue

                ref_addr = AddressRange(props.get('ref'))
                if isinstance(ref_addr, AddressRange):  # pragma: no branch
                    formula = ws[address].value
                    for i, row in enumerate(ref_addr.rows, start=1):
                        for j, addr in enumerate(row, start=1):
                            ws[addr.coordinate] = ARRAY_FORMULA_FORMAT % (
                                formula[1:], i, j, *ref_addr.size)

    def old_load_array_formulas(self):  # pragma: no cover
        """expand array formulas"""
        # formula_attributes was dropped in openpyxl 3.0.8
        # https://foss.heptapod.net/openpyxl/openpyxl/-/
        #   commit/b71b6ba667e9fcf8de3f899382d446626e55970c
        for ws in self.workbook:
            for address, props in ws.formula_attributes.items():
                if props.get('t') != 'array':
                    continue  # pragma: no cover

                # get the reference address for the array formula
                ref_addr = AddressRange(props.get('ref'))

                if isinstance(ref_addr, AddressRange):
                    formula = ws[address].value
                    for i, row in enumerate(ref_addr.rows, start=1):
                        for j, addr in enumerate(row, start=1):
                            ws[addr.coordinate] = ARRAY_FORMULA_FORMAT % (
                                formula[1:], i, j, *ref_addr.size)

    def set_sheet(self, s):
        self.workbook.active = self.workbook.index(self.workbook[s])
        self.workbook_dataonly.active = self.workbook_dataonly.index(
            self.workbook_dataonly[s])
        return self.workbook.active

    @staticmethod
    def from_excel(value, *args, **kwargs):
        # ::HACK:: excel thinks that 1900/02/29 was a thing.  In certain
        # circumstances openpyxl will return a datetime.  This is a problem
        # as we don't want them, and having been mapped to datetime
        # information may have been lost, so ignore the conversions
        return value

    def get_range(self, address):
        if not is_address(address):
            address = AddressRange(address)

        if address.has_sheet:
            sheet = self.workbook[address.sheet]
            sheet_dataonly = self.workbook_dataonly[address.sheet]
        else:
            sheet = self.workbook.active
            sheet_dataonly = self.workbook_dataonly.active

        with mock.patch('openpyxl.worksheet._reader.from_excel',
                        self.from_excel):
            # work around type coercion to datetime that causes some issues

            if address.is_unbounded_range:
                # bound the address range to the data in the spreadsheet
                address = address & AddressRange(
                    (1, 1, *self.max_col_row(sheet.title)),
                    sheet=sheet.title)

            cells = sheet[address.coordinate]
            cells_dataonly = sheet_dataonly[address.coordinate]
            if isinstance(cells, (Cell, MergedCell)):
                return _OpxCell(cells, cells_dataonly, address)
            else:
                return _OpxRange(cells, cells_dataonly, address)

    def get_used_range(self):
        return self.workbook.active.iter_rows()

    def get_active_sheet_name(self):
        return self.workbook.active.title


class ExcelOpxWrapperNoData(ExcelOpxWrapper):
    """ ExcelWrapper interface from openpyxl workbook,
        without data_only workbook """

    @staticmethod
    def excel_value(formula, value):
        """A openpyxl sheet does not have values for formula cells"""
        return None if formula else value

    class OpxRange(_OpxRange):
        def __new__(cls, range_data):
            values = tuple(
                tuple(ExcelOpxWrapperNoData.excel_value(*cell)
                      for cell in zip(row_f, row_v))
                for row_f, row_v in zip(range_data.formula, range_data.values)
            )
            return ExcelWrapper.RangeData.__new__(
                cls, range_data.address, range_data.formula, values)

    class OpxCell(_OpxCell):
        def __new__(cls, cell_data):
            value = ExcelOpxWrapperNoData.excel_value(
                cell_data.formula, cell_data.values)
            return ExcelWrapper.RangeData.__new__(
                cls, cell_data.address, cell_data.formula, value)

    def __init__(self, workbook, filename='Unknown'):
        super().__init__(filename=filename)
        assert isinstance(workbook, Workbook)
        self.workbook = workbook
        self.workbook_dataonly = workbook
        self.load_array_formulas()

    def get_range(self, address):
        data = super().get_range(address)
        if isinstance(data.values, tuple):
            return self.OpxRange(data)
        else:
            return self.OpxCell(data)
