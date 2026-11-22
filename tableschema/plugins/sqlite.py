# -*- coding: utf-8 -*-
from __future__ import division
from __future__ import print_function
from __future__ import absolute_import
from __future__ import unicode_literals

import json
import sqlite3

from .. import exceptions
from ..storage import Storage, PublishReceipt


# Module API

class Storage(Storage):
    """SQLite storage backend with atomic, versioned publishing.

    The backend is reopenable: every operation opens its own connection to
    the database file so state survives a process exit and is shared between
    processes. For an in-memory database (`:memory:`, the default) a single
    connection is kept for the lifetime of the instance.

    # Arguments
        database (str): path to the SQLite database file

    """

    # Public

    versioned = True

    def __init__(self, **options):
        self.__database = options.get('database', ':memory:')
        self.__connection = None
        if self.__database == ':memory:':
            self.__connection = sqlite3.connect(
                ':memory:', isolation_level=None, check_same_thread=False)
        self.__prepare()

    @property
    def buckets(self):
        with self.__connect() as connection:
            rows = connection.execute(
                'SELECT bucket FROM tableschema_current '
                'UNION SELECT bucket FROM tableschema_legacy').fetchall()
        return sorted(row[0] for row in rows)

    def create(self, bucket, descriptor, force=False):
        buckets = bucket if isinstance(bucket, (list, tuple)) else [bucket]
        descriptors = descriptor if isinstance(descriptor, (list, tuple)) else [descriptor]
        if len(descriptors) == 1 and len(buckets) > 1:
            descriptors = descriptors * len(buckets)
        with self.__connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                for name, item in zip(buckets, descriptors):
                    exists = self.__exists(connection, name)
                    if exists and not force:
                        raise exceptions.StorageError(
                            'Bucket "%s" already exists' % name)
                    self.__drop(connection, name)
                    connection.execute(
                        'INSERT INTO tableschema_legacy (bucket, descriptor) '
                        'VALUES (?, ?)', (name, _dump(item)))
                connection.execute('COMMIT')
            except BaseException:
                self.__rollback(connection)
                raise

    def delete(self, bucket=None, ignore=False):
        buckets = None
        if bucket is not None:
            buckets = bucket if isinstance(bucket, (list, tuple)) else [bucket]
        with self.__connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                if buckets is None:
                    for table in ('tableschema_legacy', 'tableschema_legacy_rows',
                                  'tableschema_rows', 'tableschema_versions',
                                  'tableschema_commits', 'tableschema_current'):
                        connection.execute('DELETE FROM %s' % table)
                else:
                    for name in buckets:
                        if not self.__exists(connection, name) and not ignore:
                            raise exceptions.StorageError(
                                'Bucket "%s" does not exist' % name)
                        self.__drop(connection, name)
                connection.execute('COMMIT')
            except BaseException:
                self.__rollback(connection)
                raise

    def describe(self, bucket, descriptor=None, version=None):
        if descriptor is not None:
            with self.__connect() as connection:
                connection.execute('BEGIN IMMEDIATE')
                try:
                    connection.execute(
                        'INSERT OR REPLACE INTO tableschema_legacy '
                        '(bucket, descriptor) VALUES (?, ?)',
                        (bucket, _dump(descriptor)))
                    connection.execute('COMMIT')
                except BaseException:
                    self.__rollback(connection)
                    raise
            return descriptor
        with self.__connect() as connection:
            if version is None:
                version = self.__current_version(connection, bucket)
            if version is not None:
                row = connection.execute(
                    'SELECT descriptor FROM tableschema_versions '
                    'WHERE bucket = ? AND version = ?', (bucket, version)).fetchone()
                if row is not None:
                    return _load(row[0])
                # A bucket seeded through the legacy create/write API is
                # exposed as version v1 until a version is published.
                if version == 'v1':
                    row = connection.execute(
                        'SELECT descriptor FROM tableschema_legacy '
                        'WHERE bucket = ?', (bucket,)).fetchone()
                    if row is not None:
                        return _load(row[0])
                raise exceptions.StorageError(
                    'Version "%s" does not exist for bucket "%s"' % (
                        version, bucket))
            row = connection.execute(
                'SELECT descriptor FROM tableschema_legacy WHERE bucket = ?',
                (bucket,)).fetchone()
            if row is None:
                raise exceptions.StorageError(
                    'Bucket "%s" does not exist' % bucket)
            return _load(row[0])

    def iter(self, bucket, version=None):
        with self.__connect() as connection:
            if version is None:
                version = self.__current_version(connection, bucket)
                if version is None and self.__legacy_exists(connection, bucket):
                    version = 'v1'
            if version is not None:
                if not self.__version_exists(connection, bucket, version):
                    # A bucket seeded through the legacy create/write API is
                    # exposed as version v1 until a version is published.
                    if version != 'v1' or not self.__legacy_exists(connection, bucket):
                        raise exceptions.StorageError(
                            'Version "%s" does not exist for bucket "%s"' % (
                                version, bucket))
                    cursor = connection.execute(
                        'SELECT data FROM tableschema_legacy_rows '
                        'WHERE bucket = ? ORDER BY row_number', (bucket,))
                else:
                    cursor = connection.execute(
                        'SELECT data FROM tableschema_rows '
                        'WHERE bucket = ? AND version = ? ORDER BY row_number',
                        (bucket, version))
            else:
                cursor = connection.execute(
                    'SELECT data FROM tableschema_legacy_rows '
                    'WHERE bucket = ? ORDER BY row_number', (bucket,))
            for row in cursor:
                yield _load(row[0])

    def read(self, bucket, version=None):
        return list(self.iter(bucket, version=version))

    def write(self, bucket, rows):
        with self.__connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                exists = connection.execute(
                    'SELECT 1 FROM tableschema_legacy WHERE bucket = ?',
                    (bucket,)).fetchone()
                if exists is None:
                    raise exceptions.StorageError(
                        'Bucket "%s" does not exist' % bucket)
                connection.execute(
                    'DELETE FROM tableschema_legacy_rows WHERE bucket = ?',
                    (bucket,))
                for number, row in enumerate(rows, start=1):
                    connection.execute(
                        'INSERT INTO tableschema_legacy_rows '
                        '(bucket, row_number, data) VALUES (?, ?, ?)',
                        (bucket, number, _dump(row)))
                connection.execute('COMMIT')
            except BaseException:
                self.__rollback(connection)
                raise

    def current_version(self, bucket):
        with self.__connect() as connection:
            version = self.__current_version(connection, bucket)
            if version is None and connection.execute(
                    'SELECT 1 FROM tableschema_legacy WHERE bucket = ?',
                    (bucket,)).fetchone() is not None:
                return 'v1'
            return version

    def publish(self, bucket, descriptor, rows, commit_id, base_version=None,
                **options):
        if base_version is None:
            base_version = options.pop('expected_version', None)
        with self.__connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                # Replaying a commit returns the original receipt even if
                # newer versions have been published since then.
                receipt = connection.execute(
                    'SELECT bucket, version, base_version FROM tableschema_commits '
                    'WHERE commit_id = ?', (commit_id,)).fetchone()
                if receipt is not None:
                    if receipt[0] != bucket:
                        raise exceptions.CommitConflictError(
                            'Commit id "%s" was already used for bucket "%s"' % (
                                commit_id, receipt[0]))
                    connection.execute('COMMIT')
                    return PublishReceipt(
                        commit_id=commit_id, bucket=bucket,
                        version=receipt[1], base_version=receipt[2])

                current = self.__current_version(connection, bucket)
                if current is None and self.__legacy_exists(connection, bucket):
                    current = 'v1'
                if current != base_version:
                    raise exceptions.VersionConflictError(
                        'Bucket "%s" is at version "%s" not "%s"' % (
                            bucket, current, base_version))

                version = self.__next_version(connection, bucket)
                connection.execute(
                    'INSERT INTO tableschema_versions '
                    '(bucket, version, descriptor, commit_id, base_version) '
                    'VALUES (?, ?, ?, ?, ?)',
                    (bucket, version, _dump(descriptor), commit_id, base_version))
                for number, row in enumerate(rows, start=1):
                    connection.execute(
                        'INSERT INTO tableschema_rows '
                        '(bucket, version, row_number, data) VALUES (?, ?, ?, ?)',
                        (bucket, version, number, _dump(row)))
                connection.execute(
                    'INSERT INTO tableschema_commits '
                    '(commit_id, bucket, version, base_version) VALUES (?, ?, ?, ?)',
                    (commit_id, bucket, version, base_version))
                connection.execute(
                    'INSERT OR REPLACE INTO tableschema_current '
                    '(bucket, version) VALUES (?, ?)', (bucket, version))
                connection.execute('COMMIT')
            except BaseException:
                self.__rollback(connection)
                raise
        return PublishReceipt(
            commit_id=commit_id, bucket=bucket,
            version=version, base_version=base_version)

    # Private

    def __connect(self):
        if self.__connection is not None:
            return _Connection(self.__connection, close=False)
        connection = sqlite3.connect(
            self.__database, timeout=30, isolation_level=None,
            check_same_thread=False)
        connection.execute('PRAGMA synchronous = FULL')
        return _Connection(connection, close=True)

    def __prepare(self):
        with self.__connect() as connection:
            if self.__connection is None:
                connection.execute('PRAGMA journal_mode = WAL')
            connection.execute('BEGIN IMMEDIATE')
            try:
                connection.execute(
                    'CREATE TABLE IF NOT EXISTS tableschema_legacy ('
                    'bucket TEXT PRIMARY KEY, descriptor TEXT NOT NULL)')
                connection.execute(
                    'CREATE TABLE IF NOT EXISTS tableschema_legacy_rows ('
                    'bucket TEXT NOT NULL, row_number INTEGER NOT NULL, '
                    'data TEXT NOT NULL, PRIMARY KEY (bucket, row_number))')
                connection.execute(
                    'CREATE TABLE IF NOT EXISTS tableschema_versions ('
                    'bucket TEXT NOT NULL, version TEXT NOT NULL, '
                    'descriptor TEXT NOT NULL, commit_id TEXT NOT NULL, '
                    'base_version TEXT, PRIMARY KEY (bucket, version))')
                connection.execute(
                    'CREATE TABLE IF NOT EXISTS tableschema_rows ('
                    'bucket TEXT NOT NULL, version TEXT NOT NULL, '
                    'row_number INTEGER NOT NULL, data TEXT NOT NULL, '
                    'PRIMARY KEY (bucket, version, row_number))')
                connection.execute(
                    'CREATE TABLE IF NOT EXISTS tableschema_commits ('
                    'commit_id TEXT PRIMARY KEY, bucket TEXT NOT NULL, '
                    'version TEXT NOT NULL, base_version TEXT)')
                connection.execute(
                    'CREATE TABLE IF NOT EXISTS tableschema_current ('
                    'bucket TEXT PRIMARY KEY, version TEXT NOT NULL)')
                connection.execute('COMMIT')
            except BaseException:
                self.__rollback(connection)
                raise

    def __exists(self, connection, bucket):
        return connection.execute(
            'SELECT 1 FROM tableschema_current WHERE bucket = ? '
            'UNION SELECT 1 FROM tableschema_legacy WHERE bucket = ?',
            (bucket, bucket)).fetchone() is not None

    def __drop(self, connection, bucket):
        for table in ('tableschema_legacy', 'tableschema_legacy_rows',
                      'tableschema_rows', 'tableschema_versions',
                      'tableschema_commits', 'tableschema_current'):
            connection.execute(
                'DELETE FROM %s WHERE bucket = ?' % table, (bucket,))

    def __legacy_exists(self, connection, bucket):
        return connection.execute(
            'SELECT 1 FROM tableschema_legacy WHERE bucket = ?',
            (bucket,)).fetchone() is not None

    def __version_exists(self, connection, bucket, version):
        return connection.execute(
            'SELECT 1 FROM tableschema_versions WHERE bucket = ? AND version = ?',
            (bucket, version)).fetchone() is not None

    def __current_version(self, connection, bucket):
        row = connection.execute(
            'SELECT version FROM tableschema_current WHERE bucket = ?',
            (bucket,)).fetchone()
        return row[0] if row else None

    def __next_version(self, connection, bucket):
        rows = connection.execute(
            'SELECT version FROM tableschema_versions WHERE bucket = ?',
            (bucket,)).fetchall()
        numbers = [int(row[0][1:]) for row in rows
                   if row[0].startswith('v') and row[0][1:].isdigit()]
        if self.__legacy_exists(connection, bucket):
            numbers.append(1)
        return 'v%s' % (max(numbers) + 1 if numbers else 1)

    def __rollback(self, connection):
        try:
            connection.execute('ROLLBACK')
        except sqlite3.Error:
            pass


# Internal

class _Connection(object):

    def __init__(self, connection, close):
        self.__connection = connection
        self.__close = close

    def __enter__(self):
        return self.__connection

    def __exit__(self, type, value, traceback):
        if self.__close:
            self.__connection.close()


def _dump(value):
    return json.dumps(value, ensure_ascii=False, default=str)


def _load(value):
    return json.loads(value)
