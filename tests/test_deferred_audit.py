# -*- coding: utf-8 -*-
from __future__ import division
from __future__ import print_function
from __future__ import absolute_import
from __future__ import unicode_literals

import csv
import io

from tableschema import Table
from examples.table_deferred_audit import DeferredNextRowAudit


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


class OneShotFactory(object):

    def __init__(self, rows, events=None):
        self.rows = rows
        self.calls = 0
        self.handed = []
        self.events = events if events is not None else []

    def __call__(self):
        self.calls += 1
        if self.calls > 1:
            raise AssertionError('one-shot factory reopened')
        for row in self.rows:
            self.handed.append(row[1])
            self.events.append(('factory', row[1]))
            yield list(row)


def _run(sample_size):
    events = []
    factory = OneShotFactory(ROWS, events=events)
    table = Table(factory, schema=SCHEMA, sample_size=sample_size)
    audits = []

    def on_warning(receipt):
        events.append(('warning', receipt['warning_record']))

    def on_audit(receipt):
        events.append(('audit', receipt['sample'][1]))
        audits.append(receipt)

    adapter = DeferredNextRowAudit(
        table, on_warning=on_warning, on_audit=on_audit)
    output = []
    rows = []
    for row_number, headers, row in adapter:
        events.append(('main', row[1]))
        output.append((row_number, row[1]))
        rows.append((row_number, headers, row))

    return factory, adapter, events, audits, output, rows


def test_deferred_audit_one_shot_source_sample_before_target():
    factory, adapter, events, audits, output, rows = _run(3)

    assert factory.calls == 1
    assert factory.handed == ['record_no'] + RECORDS
    assert [record for _, record in output] == RECORDS
    assert adapter.unmatched == []
    assert len(audits) == 1
    assert audits[0]['warning_row'] == 3
    assert audits[0]['warning_record'] == 'R-101'
    assert audits[0]['sample_row_number'] == 4
    assert audits[0]['sample'][1] == 'R-102'
    # The callback is visible before the sample.  The sample is only completed
    # inside the adapter after the main iterator has produced that row.
    assert events.index(('warning', 'R-101')) < events.index(('audit', 'R-102'))
    assert events.index(('main', 'R-101')) < events.index(('audit', 'R-102'))
    assert events.index(('factory', 'R-102')) < events.index(('audit', 'R-102'))


def test_deferred_audit_one_shot_source_sample_contains_target():
    factory, adapter, events, audits, output, rows = _run(4)

    assert factory.calls == 1
    assert factory.handed == ['record_no'] + RECORDS
    assert [record for _, record in output] == RECORDS
    assert adapter.unmatched == []
    assert [receipt['sample'][1] for receipt in audits] == ['R-102']


def test_deferred_audit_does_not_read_or_duplicate_rows(monkeypatch):
    read_calls = []
    iter_calls = []
    original_read = Table.read
    original_iter = Table.iter

    def counting_read(self, *args, **kwargs):
        read_calls.append((args, kwargs))
        return original_read(self, *args, **kwargs)

    def counting_iter(self, *args, **kwargs):
        iter_calls.append((args, kwargs))
        return original_iter(self, *args, **kwargs)

    monkeypatch.setattr(Table, 'read', counting_read)
    monkeypatch.setattr(Table, 'iter', counting_iter)

    factory, adapter, events, audits, output, rows = _run(3)

    assert read_calls == []
    assert len(iter_calls) == 1
    assert factory.calls == 1
    assert factory.handed == ['record_no'] + RECORDS
    assert len(factory.handed) == len(set(factory.handed))
    assert [record for _, record in output] == RECORDS
    assert len(output) == len(RECORDS)
    assert adapter.max_pending_warnings == 1


def _write_csv(path):
    with io.open(str(path), 'w', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        for row in ROWS:
            writer.writerow(row)


def _run_csv_with_preview(path, sample_size):
    table = Table(str(path), schema=SCHEMA, sample_size=sample_size)
    stream = table._Table__stream
    events = []
    previews = []
    state = []

    def handler(exc, row_number=None, row_data=None, error_data=None):
        events.append(('warning', row_number, row_data.get('record_no')))
        state.append(('before_preview', stream._Stream__row_number,
                      [row[0] for row in stream._Stream__sample_extended_rows]))
        previews.append(table.read(limit=1, extended=True))
        state.append(('after_preview', stream._Stream__row_number,
                      [row[0] for row in stream._Stream__sample_extended_rows]))

    output = []
    stopped = None
    try:
        for row_number, headers, row in table.iter(
                extended=True, exc_handler=handler):
            events.append(('main', row_number, row[1]))
            state.append(('main', row_number, stream._Stream__row_number))
            output.append((row_number, row[1]))
    except Exception as exc:
        stopped = type(exc).__name__
    return events, previews, output, stopped, state


def test_preview_after_sample_window_loses_row(tmp_path):
    path = tmp_path / 'orders.csv'
    _write_csv(path)

    events, previews, output, stopped, state = _run_csv_with_preview(path, 3)

    # The preview reaches the row immediately after the sample window...
    assert previews == [[(4, ['order_no', 'record_no', 'warehouse'],
                          [8, 'R-102', 'W1'])]]
    # ...but the main iterator resumes after it, without any parse exception.
    assert [record for _, record in output] == ['R-100', 'R-101', 'R-103', 'R-104']
    assert ('R-102', 4) not in [(record, number) for number, record in output]
    assert [number for number, _ in output] == [2, 3, 5, 6]
    # The shared cursor moves forward inside the preview read, then is reset
    # to 0 when the preview's stream context exits.  Row 3 was already yielded
    # by the main iterator before the handler ran, which is why the next main
    # row is 5 and not 4.
    assert state == [
        ('main', 2, 2),
        ('before_preview', 3, [2, 3]),
        ('after_preview', 0, [2, 3]),
        ('main', 3, 0),
        ('main', 5, 5),
        ('main', 6, 6),
    ]
    # The CSV stream is also broken afterwards; this is a secondary effect.
    assert stopped == 'SourceError'


def test_preview_inside_sample_window_keeps_row(tmp_path):
    path = tmp_path / 'orders.csv'
    _write_csv(path)

    events, previews, output, stopped, state = _run_csv_with_preview(path, 4)

    assert previews == [[(4, ['order_no', 'record_no', 'warehouse'],
                          [8, 'R-102', 'W1'])]]
    assert [record for _, record in output] == RECORDS
    assert [number for number, _ in output] == [2, 3, 4, 5, 6]
    assert stopped == 'SourceError'


def test_one_shot_factory_preview_after_sample_window_loses_row():
    factory = OneShotFactory(ROWS)
    table = Table(factory, schema=SCHEMA, sample_size=3)
    previews = []

    def handler(exc, row_number=None, row_data=None, error_data=None):
        previews.append(table.read(limit=1, extended=True))

    output = []
    stopped = None
    try:
        for row_number, headers, row in table.iter(
                extended=True, exc_handler=handler):
            output.append((row_number, row[1]))
    except Exception as exc:
        stopped = type(exc).__name__

    assert previews == [[(4, ['order_no', 'record_no', 'warehouse'],
                          [8, 'R-102', 'W1'])]]
    # No exception at all, yet the previewed record never reaches the output.
    assert stopped is None
    assert [record for _, record in output] == ['R-100', 'R-101', 'R-103', 'R-104']
    # The factory did hand over the row exactly once; the consumer dropped it.
    assert factory.calls == 1
    assert factory.handed == ['record_no'] + RECORDS
    assert factory.handed.count('R-102') == 1


def test_one_shot_factory_without_preview_keeps_all_rows():
    factory = OneShotFactory(ROWS)
    table = Table(factory, schema=SCHEMA, sample_size=3)
    warnings = []

    def handler(exc, row_number=None, row_data=None, error_data=None):
        warnings.append((row_number, row_data.get('record_no')))

    output = []
    for row_number, headers, row in table.iter(
            extended=True, exc_handler=handler):
        output.append((row_number, row[1]))

    # Control run: no nested read means the row after the duplicate survives.
    assert warnings == [(3, 'R-101')]
    assert [record for _, record in output] == RECORDS
    assert [number for number, _ in output] == [2, 3, 4, 5, 6]
    assert factory.calls == 1
    assert factory.handed == ['record_no'] + RECORDS


def test_deferred_audit_is_transparent_and_bounded():
    direct_factory = OneShotFactory(ROWS)
    direct = Table(direct_factory, schema=SCHEMA, sample_size=3)
    direct_rows = list(
        direct.iter(extended=True, exc_handler=lambda *args, **kwargs: None))

    factory, adapter, events, audits, output, rows = _run(3)

    # Byte-for-byte same rows as a direct main iteration; nothing extra read,
    # nothing swallowed or altered.
    assert rows == direct_rows
    assert direct_factory.calls == factory.calls == 1
    assert direct_factory.handed == factory.handed == ['record_no'] + RECORDS
    # The adapter keeps one pending warning and at most the current row.
    assert adapter.max_pending_warnings == 1
    assert adapter.receipts == []
    assert adapter.last_receipt['sample'][1] == 'R-102'


def test_deferred_audit_reports_unmatched_trailing_warning():
    rows = ROWS[:3]
    factory = OneShotFactory(rows)
    table = Table(factory, schema=SCHEMA, sample_size=3)
    adapter = DeferredNextRowAudit(table)
    output = [row for _, _, row in adapter]

    assert [row[1] for row in output] == ['R-100', 'R-101']
    # There is no following row to audit, so the warning stays pending and is
    # surfaced explicitly rather than silently dropped.
    assert len(adapter.unmatched) == 1
    assert adapter.unmatched[0]['warning_row'] == 3
    assert adapter.unmatched[0]['warning_record'] == 'R-101'
    assert factory.calls == 1
    assert factory.handed == ['record_no', 'R-100', 'R-101']


def test_fail_fast_handler_stops_with_exception():
    factory = OneShotFactory(ROWS)
    table = Table(factory, schema=SCHEMA, sample_size=3)
    warnings = []

    def handler(exc, row_number=None, row_data=None, error_data=None):
        warnings.append((row_number, row_data.get('record_no')))
        raise exc

    output = []
    stopped = None
    try:
        for row_number, headers, row in table.iter(
                extended=True, exc_handler=handler):
            output.append((row_number, row[1]))
    except Exception as exc:
        stopped = (type(exc).__name__, str(exc))

    assert warnings == [(3, 'R-101')]
    assert stopped is not None
    assert stopped[0] == 'UniqueKeyError'
    assert [record for _, record in output] == ['R-100']
    assert factory.calls == 1
