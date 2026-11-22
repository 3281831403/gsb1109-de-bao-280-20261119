# -*- coding: utf-8 -*-
"""Deferred next-row audit for a one-shot table source.

The production table is consumed through the public ``Table.iter`` API only.
When a duplicate warning is deferred to ``exc_handler``, the handler records a
receipt but does not read anything.  The receipt is completed later, when the
normal main iteration reaches the following row.  Consequently:

- the main iteration never skips the audited row;
- a callable/factory source is invoked exactly once;
- only the current row is held while an audit receipt is being delivered.
"""

from __future__ import division
from __future__ import print_function
from __future__ import absolute_import
from __future__ import unicode_literals

from collections import deque


class DeferredNextRowAudit(object):
    """Wrap a ``Table`` and deliver a deferred audit sample for warnings.

    # Arguments
        table (Table): table to consume through ``Table.iter``.
        on_warning (func): called with a warning receipt as soon as the
            deferred exception handler receives it.
        on_audit (func): called with a receipt as soon as the row following a
            deferred warning is reached by the main iteration.
        keep_receipts (bool): keep delivered receipts for inspection.  The
            adapter itself holds only pending metadata and the current row.
        record_field (str/None): optional row key copied to
            ``warning_record`` (defaults to ``record_no``).

    # Receipt keys
        warning_exception: the deferred exception instance.
        warning_row: row number that triggered the warning.
        warning_record: the ``record_no`` value of the warning row, if any.
        sample_row_number: row number of the following row.
        sample: the following row values.
        headers: headers of the following row.
    """

    def __init__(self, table, on_warning=None, on_audit=None,
                 keep_receipts=False, record_field='record_no'):
        self.__table = table
        self.__on_warning = on_warning
        self.__on_audit = on_audit
        self.__keep_receipts = keep_receipts
        self.__record_field = record_field
        self.__pending = deque()
        self.__last_receipt = None
        self.receipts = []
        self.unmatched = []
        self.max_pending_warnings = 0

    @property
    def last_receipt(self):
        """Most recently delivered receipt (at most one row is retained)."""
        return self.__last_receipt

    def __iter__(self):
        rows = self.__table.iter(
            extended=True, exc_handler=self.__handle_warning)
        for row_number, headers, row in rows:

            # A warning belongs to an earlier row; the row currently produced
            # by the main iteration is its deferred audit sample.  Warnings
            # raised while processing this same row are left pending for the
            # next iteration step.
            while self.__pending:
                if self.__pending[0]['warning_row'] >= row_number:
                    break
                warning = self.__pending.popleft()
                receipt = {
                    'warning_exception': warning['warning_exception'],
                    'warning_row': warning['warning_row'],
                    'warning_record': warning['warning_record'],
                    'sample_row_number': row_number,
                    'sample': row,
                    'headers': headers,
                }
                self.__last_receipt = receipt
                if self.__keep_receipts:
                    self.receipts.append(receipt)
                if self.__on_audit is not None:
                    self.__on_audit(receipt)

            # Always forward the main row unchanged.
            yield (row_number, headers, row)

        self.unmatched = list(self.__pending)

    def __handle_warning(self, exc, row_number=None, row_data=None,
                         error_data=None):
        record_no = None
        if row_data is not None and self.__record_field is not None:
            record_no = row_data.get(self.__record_field)
        self.__pending.append({
            'warning_exception': exc,
            'warning_row': row_number,
            'warning_record': record_no,
        })
        self.max_pending_warnings = max(
            self.max_pending_warnings, len(self.__pending))
        if self.__on_warning is not None:
            self.__on_warning({
                'warning_exception': exc,
                'warning_row': row_number,
                'warning_record': record_no,
            })


# Demo

def _demo():
    from tableschema import Table

    rows = [
        ['order_no', 'record_no', 'warehouse'],
        ['007', 'R-100', 'W1'],
        ['7', 'R-101', 'W1'],
        ['008', 'R-102', 'W1'],
        ['009', 'R-103', 'W1'],
        ['010', 'R-104', 'W1'],
    ]
    schema = {
        'fields': [
            {'name': 'order_no', 'type': 'integer'},
            {'name': 'record_no', 'type': 'string'},
            {'name': 'warehouse', 'type': 'string'},
        ],
        'primaryKey': ['order_no'],
    }

    events = []
    audited = []

    def factory():
        for row in rows:
            events.append(('factory', row[1]))
            yield list(row)

    table = Table(factory, schema=schema, sample_size=3)

    def on_warning(receipt):
        events.append(('warning', receipt['warning_record']))

    def on_audit(receipt):
        events.append(('audit', receipt['sample'][1]))
        audited.append((receipt['warning_record'], receipt['sample'][1]))

    adapter = DeferredNextRowAudit(
        table, on_warning=on_warning, on_audit=on_audit)
    output = []
    for row_number, headers, row in adapter:
        events.append(('main', row[1]))
        output.append(row)

    print('event order:')
    for event in events:
        print('  %-8s %s' % event)
    print('main records: %s' % [row[1] for row in output])
    print('audit receipts: %s' % audited)
    print('unmatched warnings: %s' % adapter.unmatched)


if __name__ == '__main__':
    _demo()
