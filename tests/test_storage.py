# -*- coding: utf-8 -*-
from __future__ import division
from __future__ import print_function
from __future__ import absolute_import
from __future__ import unicode_literals

import os

import pytest

from tableschema import Table, Storage, exceptions


# General

SCHEMA_V1 = {
    'fields': [
        {'name': 'id', 'type': 'integer'},
        {'name': 'name', 'type': 'string'},
    ],
}
SCHEMA_V2 = {
    'fields': [
        {'name': 'id', 'type': 'integer'},
        {'name': 'label', 'type': 'string'},
    ],
}


@pytest.fixture
def storage(tmpdir):
    return Storage.connect(
        'sqlite', database=str(tmpdir.join('storage.db')))


@pytest.fixture
def seeded(storage):
    storage.publish(
        'stock', SCHEMA_V1, [['1', 'a'], ['2', 'b']],
        commit_id='seed', base_version=None)
    return storage


class LegacyStorage(Storage):

    def __init__(self, **options):
        self.data = {}

    @property
    def buckets(self):
        return list(self.data)

    def create(self, bucket, descriptor, force=False):
        self.data[bucket] = []

    def delete(self, bucket=None, ignore=False):
        pass

    def describe(self, bucket, descriptor=None):
        if descriptor is not None:
            return descriptor
        return SCHEMA_V1

    def iter(self, bucket):
        return iter(self.data[bucket])

    def read(self, bucket):
        return list(self.data[bucket])

    def write(self, bucket, rows):
        self.data[bucket] = list(rows)


# Publishing

def test_publish_creates_first_version(storage):
    receipt = storage.publish(
        'stock', SCHEMA_V1, [['1', 'a']], commit_id='c1', base_version=None)
    assert receipt.commit_id == 'c1'
    assert receipt.base_version is None
    assert receipt.version == 'v1'
    assert storage.current_version('stock') == 'v1'
    assert storage.describe('stock') == SCHEMA_V1
    assert storage.read('stock') == [['1', 'a']]


def test_publish_consumes_generator_lazily(storage):
    published = []

    def rows():
        for row in [['1', 'a'], ['2', 'b']]:
            published.append(row)
            assert storage.current_version('stock') is None
            yield row

    storage.publish(
        'stock', SCHEMA_V1, rows(), commit_id='c1', base_version=None)
    assert published == [['1', 'a'], ['2', 'b']]
    assert storage.read('stock') == [['1', 'a'], ['2', 'b']]


def test_publish_failure_keeps_previous_version(seeded):
    def rows():
        yield ['1', 'x']
        raise RuntimeError('boom')

    with pytest.raises(RuntimeError):
        seeded.publish(
            'stock', SCHEMA_V2, rows(), commit_id='bad', base_version='v1')
    assert seeded.current_version('stock') == 'v1'
    assert seeded.describe('stock') == SCHEMA_V1
    assert seeded.read('stock') == [['1', 'a'], ['2', 'b']]
    assert seeded.publish(
        'stock', SCHEMA_V2, [['1', 'x']], commit_id='bad', base_version='v1'
    ).version == 'v2'


def test_publish_conflict_does_not_overwrite(seeded):
    first = seeded.publish(
        'stock', SCHEMA_V2, [['1', 'x']], commit_id='P', base_version='v1')
    assert first.version == 'v2'
    with pytest.raises(exceptions.VersionConflictError):
        seeded.publish(
            'stock', SCHEMA_V1, [['9', 'z']], commit_id='Q', base_version='v1')
    assert seeded.current_version('stock') == 'v2'
    assert seeded.read('stock') == [['1', 'x']]


def test_replay_returns_original_receipt(seeded):
    first = seeded.publish(
        'stock', SCHEMA_V2, [['1', 'x']], commit_id='P', base_version='v1')
    third = seeded.publish(
        'stock', SCHEMA_V1, [['9', 'z']], commit_id='R', base_version='v2')
    assert third.version == 'v3'
    replay = seeded.publish(
        'stock', SCHEMA_V2, [['1', 'x']], commit_id='P', base_version='v1')
    assert dict(replay) == dict(first)
    assert seeded.current_version('stock') == 'v3'
    assert seeded.read('stock') == [['9', 'z']]


def test_publish_rejects_commit_id_reuse_for_other_bucket(seeded):
    seeded.publish(
        'stock', SCHEMA_V2, [['1', 'x']], commit_id='P', base_version='v1')
    with pytest.raises(exceptions.CommitConflictError):
        seeded.publish(
            'other', SCHEMA_V1, [['1', 'a']], commit_id='P', base_version=None)


def test_reopened_backend_sees_committed_state(tmpdir):
    path = str(tmpdir.join('storage.db'))
    first = Storage.connect('sqlite', database=path)
    first.publish(
        'stock', SCHEMA_V1, [['1', 'a']], commit_id='seed', base_version=None)
    first.publish(
        'stock', SCHEMA_V2, [['1', 'x']], commit_id='P', base_version='v1')

    reopened = Storage.connect('sqlite', database=path)
    assert reopened.current_version('stock') == 'v2'
    assert reopened.read('stock') == [['1', 'x']]
    assert dict(reopened.publish(
        'stock', SCHEMA_V2, [['1', 'x']], commit_id='P', base_version='v1'
    )) == {
        'commit_id': 'P', 'bucket': 'stock',
        'version': 'v2', 'base_version': 'v1'}


def test_unpublished_crash_leaves_no_version(tmpdir):
    path = str(tmpdir.join('storage.db'))
    first = Storage.connect('sqlite', database=path)
    first.publish(
        'stock', SCHEMA_V1, [['1', 'a']], commit_id='seed', base_version=None)

    def rows():
        yield ['1', 'x']
        raise RuntimeError('crash')

    with pytest.raises(RuntimeError):
        first.publish(
            'stock', SCHEMA_V2, rows(), commit_id='P', base_version='v1')

    reopened = Storage.connect('sqlite', database=path)
    assert reopened.current_version('stock') == 'v1'
    assert reopened.read('stock') == [['1', 'a']]
    # The failed commit id was never published and can be retried.
    receipt = reopened.publish(
        'stock', SCHEMA_V2, [['1', 'x']], commit_id='P', base_version='v1')
    assert receipt.version == 'v2'


def test_legacy_bucket_is_exposed_as_v1(storage):
    storage.create('stock', SCHEMA_V1)
    storage.write('stock', [['1', 'a']])
    assert storage.current_version('stock') == 'v1'
    assert storage.describe('stock', version='v1') == SCHEMA_V1
    assert storage.read('stock', version='v1') == [['1', 'a']]

    receipt = storage.publish(
        'stock', SCHEMA_V2, [['1', 'x']], commit_id='P', base_version='v1')
    assert receipt.version == 'v2'
    assert storage.read('stock') == [['1', 'x']]
    assert storage.read('stock', version='v1') == [['1', 'a']]


# Readers

def _fields(descriptor):
    return [(field['name'], field['type']) for field in descriptor['fields']]


def test_reader_keeps_its_version(seeded):
    reader = Table('stock', storage=seeded)
    assert reader.version == 'v1'
    assert _fields(reader.infer()) == _fields(SCHEMA_V1)
    iterator = reader.iter()
    assert next(iterator) == [1, 'a']

    seeded.publish(
        'stock', SCHEMA_V2, [['1', 'x'], ['2', 'y']],
        commit_id='P', base_version='v1')
    seeded.publish(
        'stock', SCHEMA_V1, [['9', 'z']], commit_id='R', base_version='v2')

    assert reader.version == 'v1'
    assert list(iterator) == [[2, 'b']]
    assert _fields(reader.schema.descriptor) == _fields(SCHEMA_V1)

    fresh = Table('stock', storage=seeded)
    assert fresh.version == 'v3'
    fresh.infer()
    assert fresh.read() == [[9, 'z']]


def test_reader_can_pin_a_version(seeded):
    seeded.publish(
        'stock', SCHEMA_V2, [['1', 'x']], commit_id='P', base_version='v1')
    reader = Table('stock', storage=seeded, version='v1')
    assert reader.version == 'v1'
    assert reader.read() == [['1', 'a'], ['2', 'b']]
    assert _fields(reader.infer()) == _fields(SCHEMA_V1)


# Table.save

def test_save_publishes_descriptors_and_rows_together(storage):
    table = Table([['id', 'name'], ['1', 'a']], schema=SCHEMA_V1)
    receipt = table.save('stock', storage=storage, commit_id='c1')
    assert receipt.version == 'v1'
    assert _fields(storage.describe('stock')) == _fields(SCHEMA_V1)
    assert storage.read('stock') == [['1', 'a']]

    table = Table([['id', 'label'], ['1', 'x']], schema=SCHEMA_V2)
    receipt = table.save(
        'stock', storage=storage, commit_id='c2', base_version='v1')
    assert receipt.version == 'v2'
    assert _fields(storage.describe('stock')) == _fields(SCHEMA_V2)
    assert storage.read('stock') == [['1', 'x']]


def test_save_generator_failure_is_atomic(seeded):
    def rows():
        yield ['id', 'name']
        yield ['1', 'a']
        raise RuntimeError('boom')

    table = Table(rows, schema=SCHEMA_V1)
    with pytest.raises(Exception):
        table.save('stock', storage=seeded, commit_id='bad', base_version='v1')
    assert seeded.current_version('stock') == 'v1'
    assert _fields(seeded.describe('stock')) == _fields(SCHEMA_V1)
    assert seeded.read('stock') == [['1', 'a'], ['2', 'b']]


def test_save_conflict(seeded):
    seeded.publish(
        'stock', SCHEMA_V2, [['1', 'x']], commit_id='P', base_version='v1')
    table = Table([['id', 'name'], ['9', 'z']], schema=SCHEMA_V1)
    with pytest.raises(exceptions.VersionConflictError):
        table.save(
            'stock', storage=seeded, commit_id='Q', base_version='v1')
    assert seeded.current_version('stock') == 'v2'
    assert seeded.read('stock') == [['1', 'x']]


# Legacy plugins

def test_legacy_plugin_keeps_create_write():
    storage = LegacyStorage()
    table = Table([['id', 'name'], ['1', 'a']], schema=SCHEMA_V1)
    assert table.save('stock', storage=storage) is storage
    assert storage.data['stock'] == [['1', 'a']]


def test_legacy_plugin_rejects_versioned_save_before_changes():
    storage = LegacyStorage()
    table = Table([['id', 'name'], ['1', 'a']], schema=SCHEMA_V1)
    with pytest.raises(exceptions.UnsupportedVersioningError):
        table.save('stock', storage=storage, versioned=True)
    assert storage.data == {}
    with pytest.raises(exceptions.UnsupportedVersioningError):
        table.save('stock', storage=storage, commit_id='c1')
    assert storage.data == {}
    with pytest.raises(exceptions.UnsupportedVersioningError):
        table.save('stock', storage=storage, base_version='v1')
    assert storage.data == {}
    with pytest.raises(exceptions.UnsupportedVersioningError):
        Table('stock', storage=storage, version='v1')
