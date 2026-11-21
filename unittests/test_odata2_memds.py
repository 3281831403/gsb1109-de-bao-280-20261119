#! /usr/bin/env python

import io
import json
import threading
import unittest

import pyslet.odata2.core as odata
import pyslet.odata2.csdl as edm
import pyslet.odata2.edmx as edmx

from pyslet.odata2 import memds
from pyslet.odata2 import metadata
from pyslet.py2 import ul
from pyslet.vfs import OSFilePath as FilePath

from test_odata2_core import DataServiceRegressionTests


def suite():
    loader = unittest.TestLoader()
    loader.testMethodPrefix = 'test'
    return unittest.TestSuite((
        loader.loadTestsFromTestCase(MemDSTests),
        loader.loadTestsFromTestCase(RegressionTests),
        loader.loadTestsFromTestCase(SnapshotReadTests)
    ))


def load_tests(loader, tests, pattern):
    return suite()


TEST_DATA_DIR = FilePath(
    FilePath(__file__).abspath().split()[0], 'data_odatav2')


class MemDSTests(unittest.TestCase):

    def setUp(self):        # noqa
        self.doc = edmx.Document()
        mdpath = TEST_DATA_DIR.join('sample_server', 'metadata.xml')
        with mdpath.open('rb') as f:
            self.doc.read(f)
        self.schema = self.doc.root.DataServices['SampleModel']
        self.containerDef = self.doc.root.DataServices[
            "SampleModel.SampleEntities"]
        self.container = memds.InMemoryEntityContainer(self.containerDef)
        self.employees = self.container.entityStorage['Employees']

    def tearDown(self):     # noqa
        pass

    def test_constructors(self):
        es = self.schema['SampleEntities.Employees']
        self.assertTrue(isinstance(es.open(), memds.EntityCollection))

    def test_length(self):
        es = self.schema['SampleEntities.Employees']
        self.assertTrue(isinstance(es, edm.EntitySet))
        with es.open() as collection:
            self.assertTrue(len(collection) == 0, "Length on load")
            self.employees.data["ABCDE"] = (
                ul("ABCDE"), ul("John Smith"), None, None)
            self.assertTrue(len(collection) == 1, "Length after insert")
            self.employees.data["FGHIJ"] = (
                ul("FGHIJ"), ul("Jane Smith"), None, None)
            self.assertTrue(len(collection) == 2, "Length after 2xinsert")
            del collection["ABCDE"]
            self.assertTrue(len(collection) == 1, "Length after delete")

    def test_entity_set_data(self):
        self.employees.data["ABCDE"] = (ul("ABCDE"), ul("John Smith"), None,
                                        None)
        self.employees.data["FGHIJ"] = (ul("FGHIJ"), ul("Jane Smith"), None,
                                        None)


class RegressionTests(DataServiceRegressionTests):

    def setUp(self):        # noqa
        DataServiceRegressionTests.setUp(self)
        self.container = memds.InMemoryEntityContainer(
            self.ds['RegressionModel.RegressionContainer'])

    def test_all_tests(self):
        self.run_combined()


SHOP_MODEL = """<?xml version="1.0" encoding="utf-8" standalone="yes" ?>
<edmx:Edmx Version="1.0"
    xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx"
    xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata">
    <edmx:DataServices m:DataServiceVersion="2.0">
        <Schema Namespace="ShopModel"
            xmlns="http://schemas.microsoft.com/ado/2006/04/edm">
            <EntityType Name="Product">
                <Key><PropertyRef Name="ID"/></Key>
                <Property Name="ID" Type="Edm.String" Nullable="false"/>
                <Property Name="Active" Type="Edm.Boolean" Nullable="false"/>
                <NavigationProperty Name="MainWarehouse"
                    Relationship="ShopModel.ProductMainWarehouse"
                    FromRole="Product" ToRole="Warehouse"/>
                <NavigationProperty Name="BackupWarehouse"
                    Relationship="ShopModel.ProductBackupWarehouse"
                    FromRole="Product" ToRole="Warehouse"/>
            </EntityType>
            <EntityType Name="Warehouse">
                <Key><PropertyRef Name="ID"/></Key>
                <Property Name="ID" Type="Edm.String" Nullable="false"/>
                <Property Name="Region" Type="Edm.String" Nullable="true"/>
            </EntityType>
            <Association Name="ProductMainWarehouse">
                <End Role="Product" Type="ShopModel.Product" Multiplicity="*"/>
                <End Role="Warehouse" Type="ShopModel.Warehouse"
                    Multiplicity="0..1"/>
            </Association>
            <Association Name="ProductBackupWarehouse">
                <End Role="Product" Type="ShopModel.Product" Multiplicity="*"/>
                <End Role="Warehouse" Type="ShopModel.Warehouse"
                    Multiplicity="0..1"/>
            </Association>
            <EntityContainer Name="ShopContainer"
                m:IsDefaultEntityContainer="true">
                <EntitySet Name="Products" EntityType="ShopModel.Product"/>
                <EntitySet Name="Warehouses" EntityType="ShopModel.Warehouse"/>
                <AssociationSet Name="ProductMainWarehouses"
                    Association="ShopModel.ProductMainWarehouse">
                    <End Role="Product" EntitySet="Products"/>
                    <End Role="Warehouse" EntitySet="Warehouses"/>
                </AssociationSet>
                <AssociationSet Name="ProductBackupWarehouses"
                    Association="ShopModel.ProductBackupWarehouse">
                    <End Role="Product" EntitySet="Products"/>
                    <End Role="Warehouse" EntitySet="Warehouses"/>
                </AssociationSet>
            </EntityContainer>
        </Schema>
    </edmx:DataServices>
</edmx:Edmx>
"""

#: matches only C (the active product bound to the warehouse with a Region)
FILTER_REGION_R1 = "Active and MainWarehouse/Region eq 'R1'"
#: matches A (no warehouse at all) and B (warehouse with a genuine null
#: Region) but not D (inactive, even though it shares B's warehouse)
FILTER_REGION_NULL = "Active and MainWarehouse/Region eq null"

EXPAND_MAIN_FIRST = {'MainWarehouse': None, 'BackupWarehouse': None}
EXPAND_BACKUP_FIRST = {'BackupWarehouse': None, 'MainWarehouse': None}

#: Region is not selected anywhere; Active is used for filtering only
SELECT_NO_REGION = {
    'ID': None,
    'MainWarehouse': {'ID': None},
    'BackupWarehouse': {'ID': None}}
#: Region is selected through the main warehouse only, the backup
#: relation's property of the same name remains unselected
SELECT_WITH_REGION = {
    'ID': None,
    'MainWarehouse': {'ID': None, 'Region': None},
    'BackupWarehouse': {'ID': None}}


class SnapshotReadTests(unittest.TestCase):

    """Tests filtering on unselected properties and the consistency of
    entities read while concurrent updates change navigation bindings.

    The model has Products with a filterable Active flag and two
    navigation properties (MainWarehouse and BackupWarehouse) that both
    target Warehouses.  Warehouse.Region is nullable: WB has a genuine
    null Region, WC has Region 'R1'.  Product A has no warehouse, B is
    bound to WB, C is bound to WC and D is inactive and bound to WB."""

    def setUp(self):        # noqa
        doc = metadata.Document()
        doc.read(io.BytesIO(SHOP_MODEL.encode('utf-8')))
        ds = doc.root.DataServices
        self.container = memds.InMemoryEntityContainer(
            ds['ShopModel.ShopContainer'])
        self.products = ds['ShopModel.ShopContainer.Products']
        self.warehouses = ds['ShopModel.ShopContainer.Warehouses']
        with self.warehouses.open() as coll:
            w = coll.new_entity()
            w['ID'].set_from_value('WB')
            # Region left genuinely null
            coll.insert_entity(w)
            w = coll.new_entity()
            w['ID'].set_from_value('WC')
            w['Region'].set_from_value('R1')
            coll.insert_entity(w)
        with self.products.open() as coll:
            self.add_product(coll, 'A', True)
            self.add_product(coll, 'B', True, main='WB', backup='WC')
            self.add_product(coll, 'C', True, main='WC', backup='WB')
            self.add_product(coll, 'D', False, main='WB', backup='WC')

    def tearDown(self):     # noqa
        pass

    @staticmethod
    def add_product(coll, pid, active, main=None, backup=None):
        p = coll.new_entity()
        p['ID'].set_from_value(pid)
        p['Active'].set_from_value(active)
        if main is not None:
            p['MainWarehouse'].bind_entity(main)
        if backup is not None:
            p['BackupWarehouse'].bind_entity(backup)
        coll.insert_entity(p)

    def query(self, filter_str=None, expand=None, select=None, key=None):
        with self.products.open() as coll:
            if filter_str is not None:
                coll.set_filter(odata.CommonExpression.from_str(filter_str))
            if expand is not None or select is not None:
                coll.set_expand(expand, select)
            if key is None:
                return list(coll.itervalues())
            else:
                return coll[key]

    @staticmethod
    def to_json(entity):
        return json.loads(''.join(entity.generate_entity_type_in_json()))

    def test_filter_results(self):
        # equality on the current warehouse's Region selects C only
        entities = self.query(FILTER_REGION_R1)
        self.assertEqual([e.key() for e in entities], ['C'])
        # eq null selects both A (no warehouse) and B (genuine null
        # Region); D is inactive and must not be selected even though
        # it is bound to the same warehouse as B
        entities = self.query(FILTER_REGION_NULL)
        self.assertEqual([e.key() for e in entities], ['A', 'B'])

    def test_unselected_region_still_filters(self):
        # Region is not selected but the filter must still see the
        # stored values, i.e. an unselected Region is not treated as
        # null and Active is not treated as false
        entities = self.query(FILTER_REGION_R1, EXPAND_MAIN_FIRST,
                              SELECT_NO_REGION)
        self.assertEqual([e.key() for e in entities], ['C'])
        entities = self.query(FILTER_REGION_NULL, EXPAND_MAIN_FIRST,
                              SELECT_NO_REGION)
        self.assertEqual([e.key() for e in entities], ['A', 'B'])

    def test_region_output_only_when_selected(self):
        entities = self.query(FILTER_REGION_NULL, EXPAND_MAIN_FIRST,
                              SELECT_NO_REGION)
        for e in entities:
            data = self.to_json(e)
            # Active is used for filtering only and is not output
            self.assertFalse('Active' in data)
            main = data['MainWarehouse']
            if data['ID'] == 'A':
                # no warehouse at all
                self.assertTrue(main is None)
            else:
                # B: the warehouse is present but Region is not shown
                # until it is selected
                self.assertEqual(main['ID'], 'WB')
                self.assertFalse('Region' in main)
        entities = self.query(FILTER_REGION_NULL, EXPAND_MAIN_FIRST,
                              SELECT_WITH_REGION)
        for e in entities:
            data = self.to_json(e)
            main = data['MainWarehouse']
            if data['ID'] == 'A':
                # no warehouse is still distinguished from...
                self.assertTrue(main is None)
            else:
                # ...a warehouse whose Region is genuinely null
                self.assertEqual(main['ID'], 'WB')
                self.assertTrue('Region' in main)
                self.assertTrue(main['Region'] is None)
        entities = self.query(FILTER_REGION_R1, EXPAND_MAIN_FIRST,
                              SELECT_WITH_REGION)
        self.assertEqual(len(entities), 1)
        data = self.to_json(entities[0])
        self.assertEqual(data['MainWarehouse']['ID'], 'WC')
        self.assertEqual(data['MainWarehouse']['Region'], 'R1')
        # the backup relation also has a Region property (same name)
        # but it was not selected so it must not appear
        self.assertEqual(data['BackupWarehouse']['ID'], 'WB')
        self.assertFalse('Region' in data['BackupWarehouse'])

    def test_key_requests(self):
        # by-key requests apply the same filter and select rules
        e = self.query(FILTER_REGION_R1, EXPAND_MAIN_FIRST,
                       SELECT_WITH_REGION, key='C')
        data = self.to_json(e)
        self.assertEqual(data['MainWarehouse']['ID'], 'WC')
        self.assertEqual(data['MainWarehouse']['Region'], 'R1')
        self.assertFalse('Active' in data)
        for key in ('A', 'B', 'D'):
            try:
                self.query(FILTER_REGION_R1, EXPAND_MAIN_FIRST,
                           SELECT_WITH_REGION, key=key)
                self.fail("%s should be filtered out" % key)
            except KeyError:
                pass
        for key in ('A', 'B'):
            e = self.query(FILTER_REGION_NULL, EXPAND_MAIN_FIRST,
                           SELECT_WITH_REGION, key=key)
            data = self.to_json(e)
            if key == 'A':
                self.assertTrue(data['MainWarehouse'] is None)
            else:
                self.assertTrue(data['MainWarehouse']['Region'] is None)
        for key in ('C', 'D'):
            try:
                self.query(FILTER_REGION_NULL, EXPAND_MAIN_FIRST,
                           SELECT_WITH_REGION, key=key)
                self.fail("%s should be filtered out" % key)
            except KeyError:
                pass

    def controlled_write(self):
        """Rebinds C's main warehouse from WC to WB and switches WB's
        Region, as a single atomic update made through another entry
        point into the same container."""
        with self.container.lock:
            with self.warehouses.open() as wh_coll:
                wb = wh_coll['WB']
            with self.products.open() as prod_coll:
                c = prod_coll['C']
                with c['MainWarehouse'].open() as nav_coll:
                    nav_coll.replace(wb)
            with self.warehouses.open() as wh_coll:
                wb = wh_coll['WB']
                wb['Region'].set_from_value('R2')
                wh_coll.update_entity(wb)

    def race_query(self, expand, key=None):
        """Runs a filtered and expanded query, triggering the
        controlled write from another thread after C has been selected
        for the response but before its navigation properties are
        expanded.  Returns the captured entities (or entity)."""
        triggered = threading.Event()
        write_done = threading.Event()

        def writer():
            triggered.wait(10)
            self.controlled_write()
            write_done.set()

        with self.products.open() as coll:
            coll.set_filter(
                odata.CommonExpression.from_str(FILTER_REGION_R1))
            coll.set_expand(expand)
            check_filter = coll.check_filter

            def spy(entity):
                result = check_filter(entity)
                if result and entity.key() == 'C' and \
                        not triggered.is_set():
                    # C has been selected for the response; the other
                    # entry point now changes the binding...
                    triggered.set()
                    # ...and the write must be able to complete before
                    # the response is consumed downstream
                    write_done.wait(10)
                return result

            coll.check_filter = spy
            thread = threading.Thread(target=writer)
            thread.start()
            try:
                if key is None:
                    result = list(coll.itervalues())
                else:
                    result = coll[key]
            finally:
                thread.join(15)
        self.assertTrue(write_done.is_set(),
                        "controlled write did not complete")
        return result

    def check_captured_c(self, data):
        # the row must correspond to a single actual state: it was
        # captured before the write so it shows C bound to WC with
        # Region 'R1' (and the backup WB with its Region still null),
        # it must not mix the pre-write filter match with the
        # post-write binding to WB
        self.assertEqual(data['ID'], 'C')
        main = data['MainWarehouse']
        self.assertEqual(main['ID'], 'WC')
        self.assertEqual(main['Region'], 'R1')
        backup = data['BackupWarehouse']
        self.assertEqual(backup['ID'], 'WB')
        self.assertTrue(backup['Region'] is None)

    def check_post_write_state(self):
        # the write itself did happen and is visible to fresh reads
        with self.products.open() as coll:
            main = coll['C']['MainWarehouse'].get_entity()
            self.assertEqual(main.key(), 'WB')
        with self.warehouses.open() as coll:
            self.assertEqual(coll['WB']['Region'].value, 'R2')

    def test_consistent_read_collection(self):
        for expand in (EXPAND_MAIN_FIRST, EXPAND_BACKUP_FIRST):
            self.setUp()
            entities = self.race_query(expand)
            self.assertEqual([e.key() for e in entities], ['C'])
            self.check_captured_c(self.to_json(entities[0]))
            self.check_post_write_state()

    def test_consistent_read_by_key(self):
        for expand in (EXPAND_MAIN_FIRST, EXPAND_BACKUP_FIRST):
            self.setUp()
            e = self.race_query(expand, key='C')
            self.check_captured_c(self.to_json(e))
            self.check_post_write_state()


if __name__ == "__main__":
    unittest.main()
