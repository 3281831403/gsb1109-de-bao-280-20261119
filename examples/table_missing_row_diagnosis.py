# -*- coding: utf-8 -*-
"""Reproduce and explain the "one row missing after a deferred warning" case.

Run from the repository root:

    python examples/table_missing_row_diagnosis.py

Two channels are compared:

A. A re-readable CSV file.
B. A one-shot callable factory that records exactly which rows it handed out.

Both use order numbers ``007`` and ``7``; after integer casting they are equal,
so the second row triggers a duplicate-primary-key warning.  The deferred
handler explicitly calls ``Table.read(limit=1, extended=True)`` to preview the
following row.  ``sample_size`` is varied so that the previewed row sits inside
the startup sample or immediately after it.

The comparison proves:

- ``sample_size=3`` (preview row just after the sample): both channels lose
  ``R-102`` although no exception is reported on channel B;
- ``sample_size=4`` (preview row inside the sample): both channels keep every
  row, because the preview comes from the sample buffer and never advances the
  parser;
- the factory handed ``R-102`` exactly once in every run, so neither a
  short-supplied source nor duplicate filtering explains the missing row;
- the verification path itself neither adds a row nor swallows one when it is
  used without the nested read.
"""

from __future__ import division
from __future__ import print_function
from __future__ import absolute_import
from __future__ import unicode_literals

import csv
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tableschema import Table


ROWS = [
    ['order_no', 'record_no', 'warehouse'],
    ['007', 'R-100', 'W1'],
    ['7', 'R-101', 'W1'],
    ['008', 'R-102', 'W1'],
    ['009', 'R-103', 'W1'],
    ['010', 'R-104', 'W1'],
]
SCHEMA = {
    'fields': [
        {'name': 'order_no', 'type': 'integer'},
        {'name': 'record_no', 'type': 'string'},
        {'name': 'warehouse', 'type': 'string'},
    ],
    'primaryKey': ['order_no'],
}
RECORDS = [row[1] for row in ROWS[1:]]
TARGET = 'R-102'


class OneShotFactory(object):

    def __init__(self, rows):
        self.rows = rows
        self.calls = 0
        self.handed = []

    def __call__(self):
        self.calls += 1
        if self.calls > 1:
            raise AssertionError('factory reopened')
        for row in self.rows:
            self.handed.append(row[1])
            yield list(row)


def write_csv(path):
    with io.open(path, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        for row in ROWS:
            writer.writerow(row)


def stream_state(table):
    stream = table._Table__stream
    return (stream._Stream__row_number,
            [row[0] for row in stream._Stream__sample_extended_rows])


def run_with_preview(table):
    """Deferred handler + explicit nested preview read, fully instrumented."""
    stream = table._Table__stream
    receipt = {}
    main = []
    stopped = None

    def handler(exc, row_number=None, row_data=None, error_data=None):
        receipt['exception'] = type(exc).__name__
        receipt['warning_row'] = row_number
        receipt['warning_record'] = row_data.get('record_no')
        receipt['before_preview'] = stream_state(table)
        receipt['preview'] = table.read(limit=1, extended=True)
        receipt['after_preview'] = stream_state(table)

    try:
        for row_number, headers, row in table.iter(
                extended=True, exc_handler=handler):
            main.append((row_number, row[1], stream._Stream__row_number))
    except Exception as exc:
        stopped = '%s: %s' % (type(exc).__name__, exc)
    return receipt, main, stopped


def run_with_deferred_audit(table):
    """Same source, but the audit sample is taken from the main iteration."""
    from examples.table_deferred_audit import DeferredNextRowAudit

    audit = []

    def on_audit(record):
        audit.append((record['warning_row'], record['warning_record'],
                      record['sample_row_number'], record['sample'][1]))

    adapter = DeferredNextRowAudit(table, on_audit=on_audit)
    main = [(row_number, row[1]) for row_number, _, row in adapter]
    return audit, main, adapter.unmatched


def report(title, receipt, main, stopped, factory=None, audit=None,
           unmatched=None):
    print('\n%s' % title)
    print('-' * len(title))
    print('warning: %s at row %s (%s)' % (
        receipt.get('exception'), receipt.get('warning_row'),
        receipt.get('warning_record')))
    print('preview: %s' % receipt.get('preview'))
    print('shared cursor before preview: %s' % (receipt.get('before_preview'),))
    print('shared cursor after preview:  %s' % (receipt.get('after_preview'),))
    print('main rows (row_number, record_no, cursor): %s' % main)
    print('main records: %s' % [record for _, record, _ in main])
    print('missing: %s' % [r for r in RECORDS
                           if r not in [record for _, record, _ in main]])
    print('stopped: %s' % stopped)
    if factory is not None:
        print('factory calls: %s' % factory.calls)
        print('factory handed: %s' % factory.handed)
        print('factory handed %s exactly once: %s' % (
            TARGET, factory.handed.count(TARGET) == 1))
    if audit is not None:
        print('audit receipts: %s' % audit)
        print('unmatched warnings: %s' % unmatched)


def main():
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        os.pardir, 'tmp')
    if not os.path.exists(base):
        os.makedirs(base)
    csv_path = os.path.join(base, 'orders_missing_row.csv')
    write_csv(csv_path)

    print('source records: %s' % RECORDS)
    print('007 and 7 both cast to integer 7; the second row is the warning.')
    print('audit target: %s (first record after the warning)' % TARGET)

    for sample_size in (3, 4):
        print('\n' + '=' * 78)
        print('sample_size=%s (%s)' % (
            sample_size,
            'preview row just after sample' if sample_size == 3
            else 'preview row inside sample'))

        csv_table = Table(csv_path, schema=SCHEMA, sample_size=sample_size)
        receipt, rows, stopped = run_with_preview(csv_table)
        report('A. re-readable CSV, nested preview', receipt, rows, stopped)

        factory = OneShotFactory(ROWS)
        factory_table = Table(factory, schema=SCHEMA, sample_size=sample_size)
        receipt, rows, stopped = run_with_preview(factory_table)
        report('B. one-shot factory, nested preview', receipt, rows, stopped,
               factory)

    print('\n' + '=' * 78)
    print('control sample_size=3: no nested read, audit from the main stream')
    factory = OneShotFactory(ROWS)
    table = Table(factory, schema=SCHEMA, sample_size=3)
    audit, rows, unmatched = run_with_deferred_audit(table)
    print('main rows: %s' % rows)
    print('main records: %s' % [record for _, record in rows])
    print('missing: %s' % [r for r in RECORDS
                           if r not in [record for _, record in rows]])
    print('factory calls: %s' % factory.calls)
    print('factory handed: %s' % factory.handed)
    print('audit receipts: %s' % audit)
    print('unmatched warnings: %s' % unmatched)
    print('all expected exactly once: %s' % (
        [record for _, record in rows] == RECORDS and
        len(set(record for _, record in rows)) == len(RECORDS)))


if __name__ == '__main__':
    main()
