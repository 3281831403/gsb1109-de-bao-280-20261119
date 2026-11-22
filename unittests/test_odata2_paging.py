#! /usr/bin/env python
"""Shared paging conformance tests for the in-memory and SQLite providers.

The tests arrange products whose amounts include both ordinary decimals
(9.99 and 10.01) and distinct decimals that collapse to the same float,
and whose valid times share one absolute instant while carrying
different offsets (including a clock face that is later while the
instant is actually earlier).  Ordering is by amount, then absolute
instant, then product key even though amount and time are not part of
the projected fields.

Each page is requested on a newly opened collection using only the
skiptoken returned by the previous page, mirroring the way an OData
client follows the service's continuation links.  An independent,
exact calculation provides the expected key order for every page and
for the full result set."""

import decimal
import json
import logging
import unittest
from urllib.parse import urlparse

from pyslet import iso8601 as iso
from pyslet.odata2 import core
from pyslet.odata2 import csdl as edm
from pyslet.odata2 import metadata as edmx
from pyslet.py2 import range3
from pyslet.vfs import OSFilePath as FilePath

from test_rfc5023 import MockRequest


TEST_DATA_DIR = FilePath(
    FilePath(__file__).abspath().split()[0], 'data_odatav2')

#: (key, amount as text or None, valid-at ISO string, note)
PRODUCT_ROWS = (
    # amount is genuinely NULL
    ('N1', None, '2020-01-01T08:00:00.000000Z', 'null-amount-control'),
    # small amount, earlier instant
    ('L1', '0.5', '2020-01-01T07:00:00.000000Z', 'low-amount'),
    # clock face 11:00 is later than P1's 10:00, but 06:00 UTC is an
    # earlier absolute instant
    ('C1', '1.0', '2020-01-01T11:00:00.000000+05:00',
     'clock-later-instant-earlier'),
    # same amount as C1, the common absolute instant T
    ('A1', '1.0', '2020-01-01T08:00:00.000000Z', 'one-amount'),
    # same instant and numerically-equal amount as P2, different offset
    # and amount text; P1 is the last row of the first full page
    ('P1', '9.99', '2020-01-01T10:00:00.000000+02:00', 'boundary-one'),
    # first row of the next page
    ('P2', '9.990', '2020-01-01T09:00:00.000000+01:00', 'boundary-two'),
    # exact decimal differs from 9.99 but float(9.990...2) == float(9.99)
    ('P3', '9.9900000000000002',
     '2020-01-01T08:00:00.000000Z', 'float-collision'),
    ('B1', '10.01', '2020-01-01T08:00:00.000000Z', 'high-amount'),
)

ORDERBY = "Amount asc,ValidAt asc,ProductKey asc"
# amount and time are deliberately excluded from the projection
SELECT = {'ProductKey': None, 'Note': None}

FILTER_AMOUNT_FIRST = (
    "Amount ge 9.99M and "
    "ValidAt ge datetimeoffset'2020-01-01T08:00:00.000000+00:00'")
FILTER_TIME_FIRST = (
    "ValidAt ge datetimeoffset'2020-01-01T08:00:00.000000+00:00' and "
    "Amount ge 9.99M")


def oracle_order(rows):
    """Independent exact ordering: NULLs first, then Decimal, then the
    absolute unix instant, finally the key."""
    def key(row):
        product_key, amount_text, valid_at, note = row
        amount = (decimal.Decimal(amount_text)
                  if amount_text is not None else None)
        instant = iso.TimePoint.from_str(valid_at).get_unixtime()
        return (amount is not None,
                amount if amount is not None else decimal.Decimal(0),
                instant, product_key)
    return [row[0] for row in sorted(rows, key=key)]


def zone_offset_minutes(timepoint):
    """Returns the signed zone offset in minutes for a TimePoint."""
    direction, offset = timepoint.get_zone()
    if direction is None or offset is None:
        return None
    return direction * offset


class PagingConformanceTests(unittest.TestCase):

    """Conformance rules shared by the two providers.

    Subclasses must populate :attr:`container` in setUp and may override
    :meth:`open_products` to supply a pre-written SQLite database."""

    #: page size used for the full, unfiltered export
    full_page_size = 5
    #: page size used for filtered exports (keeps P1/P2 on a boundary)
    filtered_page_size = 2

    def load_container(self):
        doc = edmx.Document()
        md_path = TEST_DATA_DIR.join('sqlds', 'paging_precision.xml')
        with md_path.open('rb') as f:
            doc.read(f)
        self.model_document = doc
        return doc.root.DataServices['PagingModel.PagingContainer']

    def build_server(self, page_size):
        """Returns a Server bound to this test's data source."""
        from pyslet.odata2 import server
        svc = server.Server('http://host/service.svc')
        svc.debugMode = True
        svc.set_model(self.model_document)
        svc.topmax = page_size
        return svc

    @staticmethod
    def http_call(svc, path):
        """Issues a JSON request and returns (status, parsed 'd')."""
        request = MockRequest(path)
        request.set_header('Accept', 'application/json')
        chunks = svc(request.environ, request.start_response)
        data = b''.join(
            chunk if isinstance(chunk, bytes) else chunk.encode('utf-8')
            for chunk in chunks)
        return request.responseCode, json.loads(data.decode('utf-8'))['d']

    def open_products(self):
        """Opens a fresh Products collection.  Override to seed data."""
        raise NotImplementedError

    def seed_product(self, collection, row):
        product_key, amount_text, valid_at, note = row
        entity = collection.new_entity()
        entity.set_key(product_key)
        if amount_text is not None:
            entity['Amount'].set_from_value(decimal.Decimal(amount_text))
        entity['ValidAt'].set_from_value(iso.TimePoint.from_str(valid_at))
        entity['Note'].set_from_value(note)
        collection.insert_entity(entity)

    def configure(self, collection, filter_text=None, select=None):
        collection.set_orderby(
            core.CommonExpression.orderby_from_str(ORDERBY))
        if filter_text is not None:
            collection.set_filter(
                core.CommonExpression.from_str(filter_text))
        if select is not None:
            collection.set_expand(None, select)

    def request_page(self, filter_text=None, select=None,
                     page_size=None, skiptoken=None):
        """Opens a new collection and returns (keys, next_skiptoken)."""
        with self.open_products() as collection:
            self.configure(collection, filter_text, select)
            collection.set_topmax(page_size)
            collection.set_page(top=None, skiptoken=skiptoken)
            keys = [entity.key() for entity in collection.iterpage()]
            return keys, collection.next_skiptoken()

    def export_all(self, filter_text=None, select=None, page_size=None):
        """Pages through the whole collection using returned tokens.

        Returns the list of keys in page order and the list of tokens
        returned by each page."""
        seen = []
        tokens = []
        skiptoken = None
        for _ in range3(100):
            keys, next_token = self.request_page(
                filter_text, select, page_size, skiptoken)
            tokens.append(next_token)
            seen.extend(keys)
            # SQLite returns None at the end; memds returns an empty page
            if not keys or next_token is None:
                break
            skiptoken = next_token
        return seen, tokens

    def test_full_export_matches_independent_order(self):
        expected = oracle_order(PRODUCT_ROWS)
        keys, tokens = self.export_all(page_size=self.full_page_size)
        self.assertEqual(keys, expected)
        # no duplicates and nothing missing
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(set(keys), set(expected))
        # the boundary pair is split across the first two pages
        first_page, _ = self.request_page(page_size=self.full_page_size)
        self.assertEqual(first_page[-1], 'P1')
        second_page, _ = self.request_page(
            page_size=self.full_page_size,
            skiptoken=tokens[0])
        self.assertEqual(second_page[0], 'P2')
        # P3, the float-colliding row, is adjacent to the boundary
        self.assertEqual(second_page[1], 'P3')

    def test_filter_argument_order_commutes(self):
        keys_a, tokens_a = self.export_all(
            FILTER_AMOUNT_FIRST, page_size=self.filtered_page_size)
        keys_b, tokens_b = self.export_all(
            FILTER_TIME_FIRST, page_size=self.filtered_page_size)
        expected = [key for key in oracle_order(PRODUCT_ROWS)
                    if key in ('P1', 'P2', 'P3', 'B1')]
        self.assertEqual(keys_a, expected)
        self.assertEqual(keys_b, expected)
        # swapping the order of the filter predicates must not change
        # the paged result or the continuation tokens
        self.assertEqual(tokens_a, tokens_b)

    def test_second_page_request_is_stable(self):
        _, tokens = self.export_all(page_size=self.full_page_size)
        first_token = tokens[0]
        page_two_a, token_a = self.request_page(
            page_size=self.full_page_size, skiptoken=first_token)
        # repeat the identical second-page request from scratch
        page_two_b, token_b = self.request_page(
            page_size=self.full_page_size, skiptoken=first_token)
        self.assertEqual(page_two_a, ['P2', 'P3', 'B1'])
        self.assertEqual(page_two_b, page_two_a)
        self.assertEqual(token_a, token_b)

    def test_null_amount_control(self):
        keys, _ = self.export_all(page_size=self.full_page_size)
        # NULL sorts first under the shared ascending convention
        self.assertEqual(keys[0], 'N1')
        with self.open_products() as collection:
            null_entity = collection['N1']
            self.assertIsNone(null_entity['Amount'].value)
            # an amount filter excludes the NULL control row
            collection.set_filter(
                core.CommonExpression.from_str("Amount ge 0M"))
            self.assertNotIn('N1', list(collection))

    def test_hidden_sort_fields_and_readback(self):
        # Amount and ValidAt are used to sort but are not projected
        keys, _ = self.export_all(
            select=SELECT, page_size=self.full_page_size)
        self.assertEqual(keys, oracle_order(PRODUCT_ROWS))
        with self.open_products() as collection:
            self.configure(collection, select=SELECT)
            projected = collection['P1']
            self.assertFalse(projected.is_selected('Amount'))
            self.assertFalse(projected.is_selected('ValidAt'))
            self.assertTrue(projected['Note'].value == 'boundary-one')
        # a full read-back preserves the original representations
        with self.open_products() as collection:
            p1 = collection['P1']
            p2 = collection['P2']
            p3 = collection['P3']
            self.assertEqual(str(p1['Amount'].value), '9.99')
            self.assertEqual(str(p2['Amount'].value), '9.990')
            self.assertEqual(
                str(p3['Amount'].value), '9.9900000000000002')
            # distinct decimals that share one float are kept distinct
            self.assertNotEqual(
                p2['Amount'].value, p3['Amount'].value)
            self.assertEqual(
                float(p2['Amount'].value), float(p3['Amount'].value))
            # offsets survive the round trip
            self.assertEqual(
                zone_offset_minutes(p1['ValidAt'].value), 120)
            self.assertEqual(
                zone_offset_minutes(p2['ValidAt'].value), 60)
            # the boundary pair shares one absolute instant
            self.assertEqual(
                p1['ValidAt'].value.sortkey(),
                p2['ValidAt'].value.sortkey())
            # unprojected single field used to verify read-back
            self.assertEqual(p1['Note'].value, 'boundary-one')
            self.assertEqual(
                collection['C1']['Note'].value,
                'clock-later-instant-earlier')
            c1 = collection['C1']['ValidAt'].value
            a1 = collection['A1']['ValidAt'].value
            p1_time = p1['ValidAt'].value
            # C1 and A1 share the amount, so ValidAt is the tiebreaker
            self.assertEqual(
                collection['C1']['Amount'].value,
                collection['A1']['Amount'].value)
            # C1 has the later clock face...
            self.assertGreater(
                c1.get_calendar_time_point(),
                a1.get_calendar_time_point())
            # ...but an earlier absolute instant, so it sorts first
            self.assertLess(c1.get_unixtime(), a1.get_unixtime())
            self.assertLess(c1.get_unixtime(), p1_time.get_unixtime())
            ordered = oracle_order(PRODUCT_ROWS)
            self.assertLess(ordered.index('C1'), ordered.index('A1'))

    def test_http_paging_follows_service_next_links(self):
        """The server's own __next links must drive a complete, stable
        export with the filter predicate order swapped on a repeat."""
        svc = self.build_server(3)
        base_query = (
            "/service.svc/Products?$orderby="
            "Amount%20asc,ValidAt%20asc,ProductKey%20asc"
            "&$select=ProductKey,Note")
        path = base_query
        seen = []
        first_payload = None
        for _ in range3(100):
            status, payload = self.http_call(svc, path)
            self.assertEqual(status, 200)
            if first_payload is None:
                first_payload = payload
            seen.extend(row['ProductKey'] for row in payload['results'])
            if '__next' not in payload or not payload['results']:
                break
            parsed = urlparse(payload['__next']['uri'])
            path = parsed.path
            if parsed.query:
                path += '?' + parsed.query
        self.assertEqual(seen, oracle_order(PRODUCT_ROWS))
        # projected entities never expose the hidden sort fields
        self.assertNotIn('Amount', first_payload['results'][0])
        self.assertNotIn('ValidAt', first_payload['results'][0])
        # swapped filter predicate order gives identical results
        swapped = (
            base_query + "&$filter=" +
            FILTER_TIME_FIRST.replace(" ", "%20").replace("'", "%27"))
        status, payload = self.http_call(svc, swapped)
        self.assertEqual(status, 200)
        self.assertEqual(
            [row['ProductKey'] for row in payload['results']],
            ['P1', 'P2', 'P3'])


class InMemoryPagingTests(PagingConformanceTests):

    """Runs the conformance rules against the dictionary data source."""

    def setUp(self):  # noqa
        self.container_def = self.load_container()
        from pyslet.odata2 import memds
        self.container = memds.InMemoryEntityContainer(self.container_def)
        with self.container_def['Products'].open() as collection:
            for row in PRODUCT_ROWS:
                self.seed_product(collection, row)

    def open_products(self):
        return self.container_def['Products'].open()


class SQLitePagingTests(PagingConformanceTests):

    """Runs the conformance rules against a pre-written SQLite file.

    The database file is populated directly through sqlite3 so the
    tests exercise the fixed-version database as written, including the
    original textual representation of amounts and offsets.  Query-time
    containers only read the file; they never rewrite it."""

    def setUp(self):  # noqa
        import os
        import sqlite3
        import tempfile
        from pyslet.odata2 import sqlds
        self.container_def = self.load_container()
        self.d = tempfile.mkdtemp('.d', 'pyslet-test_odata2_paging-')
        self.db_path = os.path.join(self.d, 'paging.db')
        # create the schema through the provider, then close it so the
        # file is fully flushed before writing the fixed data set
        creator = sqlds.SQLiteEntityContainer(
            file_path=self.db_path, container=self.container_def)
        creator.create_all_tables()
        creator.close()
        table = creator.mangled_names[('Products',)]
        amount_col = creator.mangled_names[('Products', 'Amount')]
        time_col = creator.mangled_names[('Products', 'ValidAt')]
        key_col = creator.mangled_names[('Products', 'ProductKey')]
        note_col = creator.mangled_names[('Products', 'Note')]
        connection = sqlite3.connect(self.db_path)
        try:
            for product_key, amount_text, valid_at, note in PRODUCT_ROWS:
                timepoint = iso.TimePoint.from_str(valid_at)
                stored_time = timepoint.get_calendar_string(
                    basic=True, ndp=6, dp='.').ljust(27, ' ')
                connection.execute(
                    'INSERT INTO %s (%s, %s, %s, %s) VALUES (?, ?, ?, ?)' %
                    (table, key_col, amount_col, time_col, note_col),
                    (product_key, amount_text, stored_time, note))
            connection.commit()
        finally:
            connection.close()
        # the query-time container opens the already-written database
        self.container = sqlds.SQLiteEntityContainer(
            file_path=self.db_path, container=self.container_def)

    def tearDown(self):  # noqa
        if getattr(self, 'container', None) is not None:
            self.container.close()
        from pyslet.vfs import OSFilePath
        OSFilePath(self.d).rmtree(True)

    def open_products(self):
        return self.container_def['Products'].open()

    def test_database_text_is_preserved(self):
        """The stored amount and time text must survive read-back."""
        import sqlite3
        connection = sqlite3.connect(self.db_path)
        try:
            rows = dict((key, (amount, valid_at)) for key, amount, valid_at
                        in connection.execute(
                            'SELECT "ProductKey", "Amount", "ValidAt" '
                            'FROM "Products"'))
        finally:
            connection.close()
        self.assertEqual(rows['P1'], (
            '9.99', '20200101T100000.000000+0200'))
        self.assertEqual(rows['P2'], (
            '9.990', '20200101T090000.000000+0100'))
        self.assertEqual(rows['P3'], (
            '9.9900000000000002', '20200101T080000.000000Z    '))


def suite():
    loader = unittest.TestLoader()
    loader.testMethodPrefix = 'test'
    return unittest.TestSuite((
        loader.loadTestsFromTestCase(InMemoryPagingTests),
        loader.loadTestsFromTestCase(SQLitePagingTests),
    ))


def load_tests(loader, tests, pattern):
    return suite()


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    unittest.main()
