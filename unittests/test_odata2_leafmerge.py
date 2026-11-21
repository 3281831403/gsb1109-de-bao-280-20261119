#! /usr/bin/env python
"""Integration tests for leaf level merge with receipts.

The same set of scenarios is run against the in-memory provider and the
SQLite provider.  All interactions use real JSON request bodies through the
OData server's save entry points."""

import json
import shutil
import unittest

from pyslet.odata2 import memds
from pyslet.odata2 import metadata as edmx
from pyslet.odata2 import server
from pyslet.odata2 import sqlds
from pyslet.vfs import OSFilePath as FilePath

from test_rfc5023 import MockRequest


TEST_DATA_DIR = FilePath(
    FilePath(__file__).abspath().split()[0], 'data_odatav2', 'leafmerge')

SERVICE_ROOT = 'http://host/service.svc'
PRODUCT_PATH = "/service.svc/Products(1)"
COLLECTION_PATH = "/service.svc/Products"

INITIAL_PRODUCT = {
    "ProductID": 1,
    "Name": "Widget",
    "Address": {
        "City": "OldTown",
        "Province": "OldShire",
        "PostalCode": "00000",
        "Latitude": "10.0",
        "Longitude": "20.0"
    }
}


def _clone(value):
    return json.loads(json.dumps(value))


class LeafMergeScenarioTests(unittest.TestCase):

    #: overridden by subclasses: "memory" or "sqlite"
    backend = None

    def setUp(self):        # noqa
        if self.backend is None:
            self.skipTest("abstract scenario base class")
        doc = edmx.Document()
        with TEST_DATA_DIR.join('metadata.xml').open('rb') as f:
            doc.read(f)
        self.doc = doc
        self.schema = doc.root.DataServices['LeafModel']
        self.container_def = doc.root.DataServices[
            'LeafModel.LeafEntities']
        self.products_set = self.schema['LeafEntities.Products']
        self.container = self.make_container()
        self.svc = server.Server(SERVICE_ROOT)
        self.svc.set_model(doc)
        self.post_product(_clone(INITIAL_PRODUCT))

    def tearDown(self):     # noqa
        self.cleanup_container()

    # ---- backend hooks -------------------------------------------------

    def make_container(self):
        raise NotImplementedError

    def cleanup_container(self):
        raise NotImplementedError

    def reopen_container(self):
        """Reopens the backend; only the SQLite backend supports this."""
        raise NotImplementedError

    # ---- HTTP helpers --------------------------------------------------

    def _send(self, method, path, body=None, headers=None):
        request = MockRequest(path, method)
        request.set_header('Accept', 'application/json')
        if body is not None:
            data = json.dumps(body)
            request.set_header('Content-Type', 'application/json')
            request.set_header('Content-Length', str(len(data)))
            request.rfile.write(data.encode('utf-8'))
        if headers:
            for name, value in headers.items():
                request.set_header(name, value)
        request.send(self.svc)
        return request

    def post_product(self, product):
        request = self._send("POST", COLLECTION_PATH, product)
        self.assertEqual(
            request.responseCode, 201,
            "seed POST failed: %s" % request.wfile.getvalue())
        return request

    def read_product(self):
        request = self._send("GET", PRODUCT_PATH)
        self.assertEqual(request.responseCode, 200)
        receipt = request.responseHeaders.get("LEAF-RECEIPT")
        self.assertTrue(receipt, "a leaf receipt must be returned on read")
        body = json.loads(request.wfile.getvalue().decode('utf-8'))['d']
        return receipt, body

    def leaf_merge(self, receipt, changes):
        return self._send(
            "PATCH", PRODUCT_PATH, changes,
            headers={"If-Match": receipt})

    def full_replace(self, product):
        return self._send("PUT", PRODUCT_PATH, product)

    def classic_merge(self, changes):
        return self._send("MERGE", PRODUCT_PATH, changes)

    def delete_product(self):
        return self._send("DELETE", PRODUCT_PATH)

    def stored_product(self):
        with self.products_set.open() as collection:
            entity = collection[1]
            return {
                'ProductID': entity['ProductID'].value,
                'Name': entity['Name'].value,
                'Address': {
                    name: entity['Address'][name].value
                    for name in entity['Address'].iterkeys()}
            }

    # ---- scenarios -----------------------------------------------------

    def test_two_clients_both_orders_and_replay(self):
        for order in ("client1-first", "client2-first"):
            # every ordering starts from the same freshly saved result
            self.reset_to_initial()
            receipt1, _ = self.read_product()
            receipt2, _ = self.read_product()
            change1 = {"Address": {"City": "NewTown", "Province": None}}
            change2 = {"Address": {"Latitude": "40.5"}}
            if order == "client1-first":
                r1 = self.leaf_merge(receipt1, change1)
                r2 = self.leaf_merge(receipt2, change2)
            else:
                r2 = self.leaf_merge(receipt2, change2)
                r1 = self.leaf_merge(receipt1, change1)
            self.assertEqual(r1.responseCode, 204)
            self.assertEqual(r2.responseCode, 204)
            self.assertEqual(
                r1.responseHeaders.get("LEAF-MERGE-RESULT"), "applied")
            self.assertEqual(
                r2.responseHeaders.get("LEAF-MERGE-RESULT"), "applied")
            stored = self.stored_product()['Address']
            self.assertEqual(stored['City'], "NewTown")
            self.assertIsNone(stored['Province'])
            self.assertEqual(stored['Latitude'], 40.5)
            # untouched leaves are preserved
            self.assertEqual(stored['PostalCode'], "00000")
            self.assertEqual(stored['Longitude'], 20.0)
            # replaying client1's exact, already applied request
            replay = self.leaf_merge(receipt1, change1)
            self.assertEqual(replay.responseCode, 204)
            self.assertEqual(
                replay.responseHeaders.get("LEAF-MERGE-RESULT"),
                "already-applied")
            # the replay must not overwrite the latitude written by client2
            self.assertEqual(self.stored_product()['Address']['Latitude'],
                             40.5)
            self.assertEqual(self.stored_product()['Address']['City'],
                             "NewTown")

    def reset_to_initial(self):
        self.delete_product()
        self.post_product(_clone(INITIAL_PRODUCT))

    def test_full_replacement_invalidates_old_receipt(self):
        old_receipt, _ = self.read_product()
        replacement = _clone(INITIAL_PRODUCT)
        replacement['Address']['City'] = "TemporaryTown"
        self.assertEqual(self.full_replace(replacement).responseCode, 204)
        # change it back to the original value through full replacement
        self.assertEqual(
            self.full_replace(_clone(INITIAL_PRODUCT)).responseCode, 204)
        # a third client still holding the original city receipt tries to
        # update an unrelated leaf, the entity generation has moved twice
        request = self.leaf_merge(
            old_receipt, {"Address": {"PostalCode": "99999"}})
        self.assertEqual(request.responseCode, 412)
        # neither the requested leaf nor any companion leaf was written
        self.assertEqual(
            self.stored_product()['Address']['PostalCode'], "00000")

    def test_recreate_rejects_previous_instance_receipt(self):
        old_receipt, _ = self.read_product()
        self.assertEqual(self.delete_product().responseCode, 204)
        # recreate with the same business key and the same values
        self.post_product(_clone(INITIAL_PRODUCT))
        request = self.leaf_merge(
            old_receipt, {"Address": {"PostalCode": "77777"}})
        self.assertEqual(request.responseCode, 412)
        self.assertEqual(
            self.stored_product()['Address']['PostalCode'], "00000")

    def test_value_cycling_back_still_rejects_stale_receipt(self):
        stale_receipt, _ = self.read_product()
        # move the city away and back again using fresh, valid receipts
        receipt, _ = self.read_product()
        self.assertEqual(
            self.leaf_merge(
                receipt, {"Address": {"City": "AwayTown"}}).responseCode,
            204)
        receipt, _ = self.read_product()
        self.assertEqual(
            self.leaf_merge(
                receipt, {"Address": {"City": "OldTown"}}).responseCode,
            204)
        # the value matches again but the old receipt must still fail and
        # the companion leaf must not be written
        request = self.leaf_merge(
            stale_receipt,
            {"Address": {"City": "OldTown", "PostalCode": "55555"}})
        self.assertEqual(request.responseCode, 412)
        self.assertEqual(
            self.stored_product()['Address']['PostalCode'], "00000")

    def test_required_leaf_null_rejected_before_any_write(self):
        receipt, _ = self.read_product()
        request = self.leaf_merge(
            receipt,
            {"Address": {"City": None, "PostalCode": "33333"}})
        self.assertEqual(request.responseCode, 400)
        stored = self.stored_product()['Address']
        self.assertEqual(stored['City'], "OldTown")
        self.assertEqual(stored['PostalCode'], "00000")

    def test_explicit_null_differs_from_missing(self):
        receipt, _ = self.read_product()
        # province explicitly cleared, everything else simply absent
        request = self.leaf_merge(
            receipt, {"Address": {"Province": None}})
        self.assertEqual(request.responseCode, 204)
        stored = self.stored_product()['Address']
        self.assertIsNone(stored['Province'])
        self.assertEqual(stored['City'], "OldTown")
        self.assertEqual(stored['PostalCode'], "00000")

    def test_independent_leaves_do_not_conflict(self):
        receipt1, _ = self.read_product()
        first = self.leaf_merge(
            receipt1, {"Address": {"Longitude": "99.0"}})
        self.assertEqual(first.responseCode, 204)
        # a second, overlapping client changes the latitude using its own
        # untouched receipt; longitude changing elsewhere must not matter
        receipt2, _ = self.read_product()
        second = self.leaf_merge(
            receipt2, {"Address": {"Latitude": "1.5"}})
        self.assertEqual(second.responseCode, 204)
        stored = self.stored_product()['Address']
        self.assertEqual(stored['Longitude'], 99.0)
        self.assertEqual(stored['Latitude'], 1.5)

    def test_full_replacement_keeps_submitted_content(self):
        replacement = {
            "ProductID": 1,
            "Name": "Renamed Widget",
            "Address": {
                "City": "NewTown",
                "Province": None,
                "PostalCode": "11111",
                "Latitude": "1.5",
                "Longitude": "2.5"
            }
        }
        self.assertEqual(
            self.full_replace(replacement).responseCode, 204)
        stored = self.stored_product()
        self.assertEqual(stored['ProductID'], 1)
        self.assertEqual(stored['Name'], "Renamed Widget")
        self.assertEqual(stored['Address']['City'], "NewTown")
        self.assertIsNone(stored['Address']['Province'])
        self.assertEqual(stored['Address']['PostalCode'], "11111")
        self.assertEqual(stored['Address']['Latitude'], 1.5)
        self.assertEqual(stored['Address']['Longitude'], 2.5)

    def test_classic_merge_invalidates_leaf_receipt(self):
        old_receipt, _ = self.read_product()
        # an entity level (classic) merge changes the entity outside the leaf
        # protocol, all outstanding leaf receipts must be invalidated
        body = {
            "ProductID": 1,
            "Name": "Renamed Widget",
            "Address": self.stored_product()['Address']
        }
        body['Address']['Latitude'] = "10.0"
        body['Address']['Longitude'] = "20.0"
        response = self.classic_merge(body)
        self.assertEqual(response.responseCode, 204)
        request = self.leaf_merge(
            old_receipt, {"Address": {"PostalCode": "12345"}})
        self.assertEqual(request.responseCode, 412)
        self.assertEqual(
            self.stored_product()['Address']['PostalCode'], "00000")
        # classic merge leaves unprovided content untouched
        self.assertEqual(
            self.stored_product()['Address']['City'], "OldTown")

    def test_conflicting_leaf_update_is_rejected(self):
        receipt1, _ = self.read_product()
        receipt2, _ = self.read_product()
        self.assertEqual(
            self.leaf_merge(
                receipt1, {"Address": {"City": "FirstTown"}}).responseCode,
            204)
        conflict = self.leaf_merge(
            receipt2, {"Address": {"City": "SecondTown"}})
        self.assertEqual(conflict.responseCode, 412)
        self.assertEqual(
            self.stored_product()['Address']['City'], "FirstTown")


class MemoryLeafMergeTests(LeafMergeScenarioTests):

    backend = "memory"

    def make_container(self):
        return memds.InMemoryEntityContainer(self.container_def)

    def cleanup_container(self):
        pass

    def reopen_container(self):
        # the in-memory store cannot be reopened durably
        self.skipTest("in-memory backend has no durable reopen")


class SQLiteLeafMergeTests(LeafMergeScenarioTests):

    backend = "sqlite"

    def make_container(self):
        self.tmpdir = FilePath.mkdtemp('.d', 'pyslet-leafmerge-')
        self.db_path = self.tmpdir.join('leaf.db')
        container = sqlds.SQLiteEntityContainer(
            file_path=self.db_path, container=self.container_def)
        container.create_all_tables()
        return container

    def cleanup_container(self):
        self.container.close()
        self.tmpdir.rmtree(True)

    def reopen_container(self):
        self.container.close()
        self.container = sqlds.SQLiteEntityContainer(
            file_path=self.db_path, container=self.container_def)

    def test_receipts_survive_new_connection(self):
        receipt, _ = self.read_product()
        self.reopen_container()
        # the receipt remains valid after a brand new connection/container
        request = self.leaf_merge(
            receipt, {"Address": {"PostalCode": "24680"}})
        self.assertEqual(request.responseCode, 204)
        self.assertEqual(
            self.stored_product()['Address']['PostalCode'], "24680")
        # and a stale receipt remains rejected after reopening
        stale = receipt
        request = self.leaf_merge(
            stale, {"Address": {"PostalCode": "13579"}})
        self.assertEqual(request.responseCode, 412)
        self.assertEqual(
            self.stored_product()['Address']['PostalCode'], "24680")

    def test_instance_tombstone_survives_new_connection(self):
        old_receipt, _ = self.read_product()
        self.delete_product()
        self.post_product(_clone(INITIAL_PRODUCT))
        self.reopen_container()
        request = self.leaf_merge(
            old_receipt, {"Address": {"PostalCode": "86420"}})
        self.assertEqual(request.responseCode, 412)
        self.assertEqual(
            self.stored_product()['Address']['PostalCode'], "00000")


def suite():
    loader = unittest.TestLoader()
    loader.testMethodPrefix = 'test'
    return unittest.TestSuite((
        loader.loadTestsFromTestCase(MemoryLeafMergeTests),
        loader.loadTestsFromTestCase(SQLiteLeafMergeTests)
    ))


def load_tests(loader, tests, pattern):
    return suite()


if __name__ == "__main__":
    unittest.main()
