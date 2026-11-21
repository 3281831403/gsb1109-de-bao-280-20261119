#! /usr/bin/env python

"""Tests for :py:mod:`pyslet.odata2.importplan`.

The suite is built around a metadata document with:

* two different address complex types that share the name ``Address``
  in different namespaces (``ShippingModel`` and
  ``BillingModel``) with different ``Region`` defaults;
* an entity type ``Contoso.Product`` whose ``LegalRegion`` is declared
  only on its ``BaseType`` (and is therefore invisible to the in-memory
  save path);
* nullable and non-nullable leaves, an explicit ``DefaultValue``, and a
  nullable leaf that is explicitly set to null.

The final test drives the preflight and then replays the same entries
through the *real* :class:`~pyslet.odata2.memds.InMemoryEntityStore`
save path, asserting that the preflight's effective leaf values match
the values read back from the store for every supported operation.
"""

import unittest

import pyslet.odata2.csdl as edm
import pyslet.odata2.metadata as edmx
import pyslet.odata2.memds as memds
from pyslet.odata2 import importplan

MODEL = """<?xml version="1.0" encoding="utf-8" standalone="yes" ?>
<edmx:Edmx Version="1.0"
    xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx"
    xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata">
  <edmx:DataServices m:DataServiceVersion="2.0">
    <Schema Namespace="ShippingModel"
        xmlns="http://schemas.microsoft.com/ado/2006/04/edm">
      <ComplexType Name="Address">
        <Property Name="Street" Type="Edm.String" Nullable="true"/>
        <Property Name="City" Type="Edm.String" Nullable="true"/>
        <Property Name="PostalCode" Type="Edm.String" Nullable="true"/>
        <Property Name="Region" Type="Edm.String" Nullable="false"
            DefaultValue="SHIP-DEFAULT"/>
      </ComplexType>
    </Schema>
    <Schema Namespace="BillingModel"
        xmlns="http://schemas.microsoft.com/ado/2006/04/edm">
      <ComplexType Name="Address">
        <Property Name="Street" Type="Edm.String" Nullable="true"/>
        <Property Name="City" Type="Edm.String" Nullable="true"/>
        <Property Name="PostalCode" Type="Edm.String" Nullable="true"/>
        <Property Name="Region" Type="Edm.String" Nullable="false"
            DefaultValue="BILL-DEFAULT"/>
      </ComplexType>
    </Schema>
    <Schema Namespace="Contoso"
        xmlns="http://schemas.microsoft.com/ado/2006/04/edm">
      <EntityContainer Name="Warehouse"
          m:IsDefaultEntityContainer="true">
        <EntitySet Name="Products" EntityType="Contoso.Product"/>
      </EntityContainer>
      <EntityType Name="ProductBase">
        <Key>
          <PropertyRef Name="ID"/>
        </Key>
        <Property Name="ID" Type="Edm.Int32" Nullable="false"/>
        <Property Name="LegalRegion" Type="Edm.String" Nullable="false"/>
      </EntityType>
      <EntityType Name="Product" BaseType="Contoso.ProductBase">
        <Key>
          <PropertyRef Name="ID"/>
        </Key>
        <Property Name="ID" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Name" Type="Edm.String" Nullable="true"/>
        <Property Name="ShippingAddress" Type="ShippingModel.Address"
            Nullable="true"/>
        <Property Name="BillingAddress" Type="BillingModel.Address"
            Nullable="true"/>
      </EntityType>
    </Schema>
  </edmx:DataServices>
</edmx:Edmx>
"""

ADDRESSES = ('ShippingAddress', 'BillingAddress')


class ImportPlanTests(unittest.TestCase):

    def setUp(self):        # noqa
        self.doc = edmx.Document()
        self.doc.read(src=MODEL)
        self.container = memds.InMemoryEntityContainer(
            self.doc.root.DataServices['Contoso.Warehouse'])
        self.products = self.doc.root.DataServices[
            'Contoso.Warehouse.Products']

    # -- helpers ----------------------------------------------------------

    def preflight(self, entries, addresses=ADDRESSES):
        return importplan.preflight_batch(self.products, entries, addresses)

    def decisions(self, change):
        return dict((lf.path, lf.decision) for lf in change.leaves)

    def values(self, change):
        return dict((lf.path, lf.value) for lf in change.leaves)

    def read_back(self, key):
        with self.products.open() as collection:
            entity = collection[key]
        result = {}
        for name, value in entity.data_items():
            if isinstance(value, edm.Complex):
                for sub, sub_value in value.iteritems():
                    result[name + "." + sub] = sub_value.value
            else:
                result[name] = value.value
        return result

    def store_snapshot(self):
        storage = self.container.entityStorage['Products']
        return dict(storage.data)

    # -- the batch-local create/merge/replace scenario --------------------

    def new_product_entries(self):
        """A brand-new product with the three-step batch from the task.

        1. create, omitting the whole shipping address;
        2. merge only the shipping city, explicitly nulling the nullable
           postal code;
        3. full replace, omitting the whole address again."""
        return [
            {'operation': 'POST',
             'body': {'ID': 9001, 'Name': 'Widget',
                      'BillingAddress': {'Region': 'BILL-EXPLICIT'}}},
            {'operation': 'MERGE',
             'body': {'ID': 9001,
                      'ShippingAddress': {'City': 'Berlin',
                                          'PostalCode': None}}},
            {'operation': 'PUT',
             'body': {'ID': 9001, 'Name': 'Widget Mk II'}},
        ]

    def test_new_product_first_two_entries(self):
        result = self.preflight(self.new_product_entries()[:2])
        self.assertTrue(result.ok)
        self.assertEqual(len(result.changes), 2)
        post, merge = result.changes
        self.assertEqual(post.operation, 'POST')
        self.assertFalse(post.exists_before)
        self.assertTrue(post.exists_after)
        # the omitted shipping block is created from declared defaults
        self.assertEqual(
            self.decisions(post)['ShippingAddress.Region'],
            importplan.DEFAULT)
        self.assertEqual(
            self.values(post)['ShippingAddress.Region'], 'SHIP-DEFAULT')
        self.assertEqual(
            self.decisions(post)['ShippingAddress.City'],
            importplan.DEFAULT)
        self.assertIsNone(self.values(post)['ShippingAddress.City'])
        # billing Region is explicitly supplied on the create
        self.assertEqual(
            self.values(post)['BillingAddress.Region'], 'BILL-EXPLICIT')
        # merge: city provided, postal code explicitly nulled, Region kept
        self.assertEqual(
            self.decisions(merge)['ShippingAddress.City'],
            importplan.PROVIDED)
        self.assertEqual(
            self.values(merge)['ShippingAddress.City'], 'Berlin')
        self.assertEqual(
            self.decisions(merge)['ShippingAddress.PostalCode'],
            importplan.NULL)
        # The merge's kept Region is the earlier POST's default, and the
        # source says so rather than naming the current store.
        region = merge.leaf('ShippingAddress.Region')
        self.assertEqual(region.decision, importplan.KEEP)
        self.assertEqual(region.value, 'SHIP-DEFAULT')
        self.assertEqual(region.source, 'entry 0')
        # The omitted billing block is kept whole, not re-defaulted.
        billing_region = merge.leaf('BillingAddress.Region')
        self.assertEqual(billing_region.decision, importplan.KEEP)
        self.assertEqual(billing_region.value, 'BILL-EXPLICIT')

    def test_merge_does_not_invent_a_default_for_a_missing_entity(self):
        """Entry 2 alone must not claim the store's "not found" state is
        a default; it is a merge of an entity that does not exist."""
        entries = self.new_product_entries()
        result = self.preflight([entries[1]])
        self.assertFalse(result.ok)
        change = result.changes[0]
        self.assertEqual(
            change.rejections[0].code, 'missing')
        self.assertEqual(change.leaves, [])

    def test_full_replace_uses_defaults_without_backdating(self):
        entries = self.new_product_entries()
        result = self.preflight([entries[0], entries[1], entries[2]])
        post, merge, put = result.changes
        # the earlier receipts are unchanged by the later replace
        self.assertEqual(merge.leaf('ShippingAddress.Region').value,
                         'SHIP-DEFAULT')
        self.assertEqual(merge.leaf('ShippingAddress.Region').source,
                         'entry 0')
        # the replace itself uses the defaults again
        for path in ('ShippingAddress.Region', 'ShippingAddress.City',
                     'ShippingAddress.PostalCode'):
            self.assertEqual(self.decisions(put)[path], importplan.DEFAULT)
        self.assertEqual(self.values(put)['ShippingAddress.Region'],
                         'SHIP-DEFAULT')
        self.assertIsNone(self.values(put)['ShippingAddress.City'])
        self.assertIsNone(self.values(put)['ShippingAddress.PostalCode'])
        self.assertEqual(self.values(put)['BillingAddress.Region'],
                         'BILL-DEFAULT')
        self.assertEqual(put.fields['Name'], 'Widget Mk II')

    # -- the pre-existing product with a hand-edited Region ---------------

    def seed_existing_product(self):
        entries = [
            {'operation': 'POST',
             'body': {'ID': 7001, 'Name': 'Legacy',
                      'ShippingAddress': {'Region': 'HAND-EDIT',
                                          'City': 'Paris'},
                      'BillingAddress': {'Region': 'BILL-HAND'}}}]
        result = self.preflight(entries)
        self.assertTrue(result.ok)
        # materialise it through the real save path so later batches
        # see a genuinely existing entity
        self.apply_real(entries)
        return entries

    def test_existing_product_region_from_first_entry(self):
        self.seed_existing_product()
        entries = [
            {'operation': 'MERGE',
             'body': {'ID': 7001, 'ShippingAddress': {'City': 'Lyon'}}},
            {'operation': 'PUT',
             'body': {'ID': 7001, 'Name': 'Legacy II',
                      'ShippingAddress': {'City': 'Nice'}}},
        ]
        result = self.preflight(entries)
        merge, put = result.changes
        # the merge keeps the hand-edited Region and its provenance
        region = merge.leaf('ShippingAddress.Region')
        self.assertEqual(region.decision, importplan.KEEP)
        self.assertEqual(region.value, 'HAND-EDIT')
        self.assertEqual(region.source, importplan.SOURCE_STORE)
        self.assertEqual(merge.leaf('ShippingAddress.City').value, 'Lyon')
        # the replace keeps Region only because the block is supplied and
        # leaves are selected individually; the omitted whole billing
        # block goes back to its declared default.
        self.assertEqual(self.decisions(put)['ShippingAddress.Region'],
                         importplan.KEEP)
        self.assertEqual(self.values(put)['ShippingAddress.Region'],
                         'HAND-EDIT')
        self.assertEqual(self.decisions(put)['BillingAddress.Region'],
                         importplan.DEFAULT)
        self.assertEqual(self.values(put)['BillingAddress.Region'],
                         'BILL-DEFAULT')

    def test_existing_derived_batch_runs(self):
        entries = self.seed_existing_product()
        entries += [
            {'operation': 'MERGE',
             'body': {'ID': 7001, 'ShippingAddress': {'City': 'Lyon'}}},
            {'operation': 'PUT',
             'body': {'ID': 7001, 'Name': 'Legacy II',
                      'ShippingAddress': {'City': 'Nice'}}},
        ]
        result = self.preflight(entries[2:])
        self.assertTrue(result.ok)

    # -- inherited declaration evidence -----------------------------------

    def test_inherited_required_leaf_is_reported_with_evidence(self):
        result = self.preflight([{'operation': 'POST',
                                  'body': {'ID': 9002}}])
        change = result.changes[0]
        unmet = [u for u in change.unmet
                 if u.property_path == 'LegalRegion']
        self.assertEqual(len(unmet), 1)
        evidence = unmet[0]
        self.assertEqual(evidence.problem, 'inherited')
        self.assertEqual(evidence.declared_on, 'Contoso.ProductBase')
        self.assertEqual(evidence.entity_type, 'Contoso.Product')
        self.assertTrue(
            any('BaseType' in line for line in evidence.evidence))
        self.assertTrue(
            any('data_keys()' in line for line in evidence.evidence))

    def test_inherited_leaf_is_invisible_to_the_save_path(self):
        """Direct proof that the model/save path has no slot for it."""
        self.assertEqual(
            [p.name for p in self.products.entityType.Property],
            ['ID', 'Name', 'ShippingAddress', 'BillingAddress'])
        with self.products.open() as collection:
            entity = collection.new_entity()
            self.assertNotIn('LegalRegion', list(entity.data_keys()))
        # and the entity can be inserted without ever providing it
        self.apply_real([{'operation': 'POST',
                          'body': {'ID': 9003, 'Name': 'NoLegal'}}])
        self.assertEqual(self.read_back(9003)['Name'], 'NoLegal')
        self.assertNotIn('LegalRegion', self.read_back(9003))

    # -- non-mutating contract --------------------------------------------

    def test_preflight_does_not_touch_store_or_model(self):
        before = self.store_snapshot()
        properties = [p.name for p in self.products.entityType.Property]
        result = self.preflight(self.new_product_entries())
        self.assertFalse(result.store_changed)
        self.assertFalse(result.model_changed)
        self.assertEqual(self.store_snapshot(), before)
        self.assertEqual(
            [p.name for p in self.products.entityType.Property],
            properties)

    def test_preflight_json_is_serialisable(self):
        import json
        result = self.preflight(self.new_product_entries())
        text = json.dumps(result.to_dict(), default=str)
        self.assertIn('ShippingAddress.Region', text)
        self.assertIn('store_changed', text)

    # -- semantic corners -------------------------------------------------

    def test_explicit_null_and_default_are_distinct(self):
        result = self.preflight([
            {'operation': 'POST',
             'body': {'ID': 9004,
                      'ShippingAddress': {'City': 'Berlin',
                                          'PostalCode': None,
                                          'Region': 'EU'}}}])
        post = result.changes[0]
        # an explicit null is not a default, even though both end up NULL
        self.assertEqual(self.decisions(post)['ShippingAddress.PostalCode'],
                         importplan.NULL)
        self.assertEqual(self.decisions(post)['ShippingAddress.Street'],
                         importplan.DEFAULT)
        self.assertIsNone(self.values(post)['ShippingAddress.PostalCode'])
        self.assertIsNone(self.values(post)['ShippingAddress.Street'])
        self.assertEqual(self.values(post)['ShippingAddress.Region'], 'EU')

    def test_two_same_named_address_types_are_distinguished(self):
        result = self.preflight([
            {'operation': 'POST', 'body': {'ID': 9005}}])
        post = result.changes[0]
        ship = post.leaf('ShippingAddress.Region')
        bill = post.leaf('BillingAddress.Region')
        self.assertEqual(ship.declared_on, 'ShippingModel.Address')
        self.assertEqual(ship.namespace, 'ShippingModel')
        self.assertEqual(ship.value, 'SHIP-DEFAULT')
        self.assertEqual(bill.declared_on, 'BillingModel.Address')
        self.assertEqual(bill.namespace, 'BillingModel')
        self.assertEqual(bill.value, 'BILL-DEFAULT')

    def test_post_existing_and_merge_missing_are_rejected(self):
        self.apply_real([{'operation': 'POST',
                          'body': {'ID': 9006, 'Name': 'Exists'}}])
        result = self.preflight([
            {'operation': 'POST', 'body': {'ID': 9006}},
            {'operation': 'MERGE', 'body': {'ID': 9007}}])
        self.assertFalse(result.ok)
        self.assertEqual(result.changes[0].rejections[0].code, 'exists')
        self.assertEqual(result.changes[1].rejections[0].code, 'missing')

    def test_explicit_null_on_non_nullable_is_rejected(self):
        result = self.preflight([
            {'operation': 'POST',
             'body': {'ID': 9008,
                      'ShippingAddress': {'Region': None}}}])
        self.assertFalse(result.ok)
        post = result.changes[0]
        self.assertEqual(self.decisions(post)['ShippingAddress.Region'],
                         importplan.REJECTED)
        self.assertEqual(post.rejections[0].code, 'null-not-allowed')

    def test_unknown_property_is_rejected(self):
        result = self.preflight([
            {'operation': 'POST',
             'body': {'ID': 9009, 'Nmae': 'typo'}}])
        self.assertFalse(result.ok)
        self.assertEqual(result.changes[0].rejections[0].code,
                         'unknown-property')

    def test_inherited_property_is_known_but_not_writable(self):
        result = self.preflight([
            {'operation': 'POST',
             'body': {'ID': 9010, 'LegalRegion': 'EU'}}])
        change = result.changes[0]
        self.assertFalse(
            any(r.code == 'unknown-property' for r in change.rejections))
        self.assertTrue(
            any(u.property_path == 'LegalRegion' for u in change.unmet))

    def test_container_convenience_wrapper(self):
        result = self.container.preflight_import(
            'Products', self.new_product_entries())
        self.assertFalse(result.ok is False)
        self.assertFalse(result.store_changed)
        self.assertFalse(result.model_changed)
        self.assertEqual(len(result.changes), 3)

    def test_preflight_reads_but_does_not_seed_from_store(self):
        """A merge of an entity that exists only in the store keeps the
        stored value (provenance ``store``), not a model default."""
        self.apply_real([{'operation': 'POST',
                          'body': {'ID': 7003, 'Name': 'Stored',
                                   'ShippingAddress': {'Region': 'STORED'}}}])
        before = self.store_snapshot()
        result = self.preflight([
            {'operation': 'MERGE',
             'body': {'ID': 7003,
                      'ShippingAddress': {'City': 'Rome'}}}])
        self.assertTrue(result.ok, result.summary())
        region = result.changes[0].leaf('ShippingAddress.Region')
        self.assertEqual(region.decision, importplan.KEEP)
        self.assertEqual(region.value, 'STORED')
        self.assertEqual(region.source, importplan.SOURCE_STORE)
        self.assertEqual(self.store_snapshot(), before)

    def test_inherited_evidence_does_not_block_a_runnable_entry(self):
        """The inherited declaration is evidence, not a structural
        rejection: the save path does not raise for it."""
        result = self.preflight([{'operation': 'POST',
                                  'body': {'ID': 9011, 'Name': 'OK'}}])
        change = result.changes[0]
        self.assertTrue(change.ok)
        self.assertFalse(change.honoured)
        self.assertFalse(result.honoured)
        self.assertTrue(result.ok)
        self.assertTrue(any(u.problem == 'inherited'
                            for u in change.unmet))

    def test_city_only_merge_depends_on_the_earlier_create(self):
        """A pure city-only merge must resolve its other leaves from the
        create earlier in the same batch, never from the empty store."""
        entries = self.new_product_entries()
        result = self.preflight([entries[0],
                                 {'operation': 'MERGE',
                                  'body': {'ID': 9001,
                                           'ShippingAddress': {
                                               'City': 'Berlin'}}}])
        merge = result.changes[1]
        region = merge.leaf('ShippingAddress.Region')
        self.assertEqual(region.decision, importplan.KEEP)
        self.assertEqual(region.value, 'SHIP-DEFAULT')
        self.assertEqual(region.source, 'entry 0')
        billing = merge.leaf('BillingAddress.Region')
        self.assertEqual(billing.value, 'BILL-EXPLICIT')
        self.assertEqual(billing.source, 'entry 0')
        # and the store is still empty, so nothing was read from it
        self.assertEqual(self.store_snapshot(), {})

    def test_supplied_block_with_omitted_defaulted_leaf_is_not_honoured(self):
        """A supplied block selects the whole complex value, so an
        omitted non-nullable leaf is written NULL even though the model
        declares a DefaultValue.  The entry still runs; the receipt says
        the declaration was not honoured."""
        entry = {'operation': 'POST',
                 'body': {'ID': 9012,
                          'ShippingAddress': {'City': 'Oslo'}}}
        result = self.preflight([entry])
        change = result.changes[0]
        self.assertTrue(change.ok)
        self.assertFalse(change.honoured)
        leaf = change.leaf('ShippingAddress.Region')
        self.assertEqual(leaf.decision, importplan.REJECTED)
        self.assertFalse(leaf.honoured)
        self.assertTrue(any(
            u.property_path == 'ShippingAddress.Region' for u in change.unmet))
        # the real path confirms it writes NULL, ignoring SHIP-DEFAULT
        self.apply_real([entry])
        self.assertIsNone(self.read_back(9012)['ShippingAddress.Region'])

    def test_rejected_entry_does_not_change_later_receipts(self):
        """A rejected create must not leave a phantom entity behind for a
        later entry in the batch."""
        result = self.preflight([
            {'operation': 'POST',
             'body': {'ID': 9013, 'ShippingAddress': {'Region': None}}},
            {'operation': 'MERGE',
             'body': {'ID': 9013, 'ShippingAddress': {'City': 'Rome'}}}])
        self.assertFalse(result.ok)
        self.assertEqual(result.changes[0].rejections[0].code,
                         'null-not-allowed')
        # the merge still sees no entity: the failed create was atomic
        self.assertEqual(result.changes[1].rejections[0].code, 'missing')
        self.assertEqual(self.store_snapshot(), {})

    # -- replay against the real in-memory save path ----------------------

    def apply_real(self, entries):
        """Applies *entries* using the current memds save path.

        This intentionally mirrors how a JSON importer would drive the
        provider: it sets the values present in the body, selects the
        properties from the body, and calls insert/update with the
        existing merge flag.
        """
        for entry in entries:
            operation = entry['operation']
            body = entry.get('body', entry.get('data'))
            if body is None:
                body = dict((k, v) for k, v in entry.items()
                            if k != 'operation')
            with self.products.open() as collection:
                if operation == 'POST':
                    entity = collection.new_entity()
                    self._apply_body(entity, body)
                    entity.expand(None, self._select_of(body))
                    collection.insert_entity(entity)
                else:
                    key = body[self.products.keys[0]]
                    entity = collection[key]
                    self._apply_body(entity, body)
                    entity.expand(None, self._select_of(body))
                    collection.update_entity(
                        entity, merge=(operation == 'MERGE'))

    def _select_of(self, body):
        select = {}
        for name in self.products.keys:
            select[name] = None
        for name, value in body.items():
            if isinstance(value, dict):
                select[name] = dict((k, None) for k in value)
            else:
                select[name] = None
        return select

    def _apply_body(self, entity, body):
        from pyslet.odata2 import core as odata
        for name, value in body.items():
            prop = entity.type_def[name]
            if prop.complexType is not None:
                self._apply_complex(entity[name], value, odata)
            elif isinstance(value, dict):
                self._apply_complex(entity[name], value, odata)
            elif hasattr(entity[name], 'set_from_value'):
                if value is None:
                    entity[name].set_from_value(None)
                else:
                    odata.simple_value_from_json(entity[name], value)

    def _apply_complex(self, complex_value, obj, odata):
        if obj is None:
            complex_value.set_null()
            return
        for name in complex_value.iterkeys():
            if name not in obj:
                continue
            child = complex_value[name]
            value = obj[name]
            if isinstance(child, edm.Complex):
                self._apply_complex(child, value, odata)
            elif value is None:
                child.set_from_value(None)
            else:
                odata.simple_value_from_json(child, value)

    def _preflight_values(self, change, key, addresses=ADDRESSES):
        result = {}
        for name in addresses:
            for leaf in change.leaves_for(name):
                result[leaf.path] = leaf.value
        return result

    def test_effective_values_match_real_save_path(self):
        """Every address leaf value the preflight reports must match what
        the real memds path stores after that same entry."""
        entries = self.new_product_entries()
        result = self.preflight(entries)
        self.assertTrue(result.ok, result.summary())
        for change, entry in zip(result.changes, entries):
            self.apply_real([entry])
            stored = self.read_back(9001)
            for path, value in self._preflight_values(
                    change, 9001).items():
                prop_name, leaf_name = path.split(".", 1)
                actual = stored[prop_name + "." + leaf_name]
                if value is None:
                    self.assertIsNone(actual, path)
                else:
                    self.assertEqual(actual, value, path)
        # the final state after the replace is the declared defaults
        stored = self.read_back(9001)
        self.assertEqual(stored['ShippingAddress.Region'], 'SHIP-DEFAULT')
        self.assertEqual(stored['BillingAddress.Region'], 'BILL-DEFAULT')
        self.assertIsNone(stored['ShippingAddress.City'])
        self.assertEqual(stored['Name'], 'Widget Mk II')

    def test_first_two_entries_match_real_save_path(self):
        entries = self.new_product_entries()[:2]
        result = self.preflight(entries)
        self.assertTrue(result.ok, result.summary())
        self.apply_real(entries)
        stored = self.read_back(9001)
        self.assertEqual(stored['ShippingAddress.City'], 'Berlin')
        self.assertIsNone(stored['ShippingAddress.PostalCode'])
        self.assertEqual(stored['ShippingAddress.Region'], 'SHIP-DEFAULT')
        self.assertEqual(stored['BillingAddress.Region'], 'BILL-EXPLICIT')

    def test_preflight_matches_real_save_for_existing_product(self):
        self.apply_real([
            {'operation': 'POST',
             'body': {'ID': 7002, 'Name': 'Legacy',
                      'ShippingAddress': {'Region': 'HAND-EDIT'}}}])
        entries = [
            {'operation': 'MERGE',
             'body': {'ID': 7002, 'ShippingAddress': {'City': 'Lyon'}}},
            {'operation': 'PUT',
             'body': {'ID': 7002, 'Name': 'Legacy II',
                      'ShippingAddress': {'City': 'Nice'}}},
        ]
        result = self.preflight(entries)
        self.assertTrue(result.ok, result.summary())
        # check the merge against the store before applying the replace
        self.apply_real(entries[:1])
        stored = self.read_back(7002)
        merge = result.changes[0]
        for path, value in self._preflight_values(merge, 7002).items():
            prop_name, leaf_name = path.split(".", 1)
            self.assertEqual(stored[prop_name + "." + leaf_name], value,
                             path)
        self.assertEqual(stored['ShippingAddress.Region'], 'HAND-EDIT')
        self.assertEqual(stored['ShippingAddress.City'], 'Lyon')
        self.apply_real(entries[1:])
        stored = self.read_back(7002)
        put = result.changes[1]
        for path, value in self._preflight_values(put, 7002).items():
            prop_name, leaf_name = path.split(".", 1)
            self.assertEqual(stored[prop_name + "." + leaf_name], value,
                             path)


def suite():
    loader = unittest.TestLoader()
    loader.testMethodPrefix = 'test'
    return unittest.TestSuite((
        loader.loadTestsFromTestCase(ImportPlanTests),))


def load_tests(loader, tests, pattern):
    return suite()


if __name__ == "__main__":
    unittest.main()
