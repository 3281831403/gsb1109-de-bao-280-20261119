"""
Diff database schema against model definitions.

Detects basic changes:

* tables to create
    Tables in the database that no model covers are ignored, and tables
    are never proposed for dropping.
* columns to add/drop
    Column diff does not introspect types/nullability/defaults/constraints.
    Renames are shown as an add + drop.
* indexes to add/drop
    Index diff looks at columns being indexed and unique flag. Partial and
    expression indexes are compared by name only.

Usage::

    diff = diff_models(db, [User, Tweet])
    if diff:
        print(diff)

Each attribute of the result maps directly onto a SchemaMigrator call:

* ``create_tables``: model classes (in dependency order)
* ``add_columns``: model fields to add
* ``drop_columns``: list of ``(table, column name)``
* ``add_indexes``: list of :class:`IndexDiff`
* ``drop_indexes``: list of :class:`IndexDiff`

``compat_report()`` is a separate, read-only preflight check. It asks what
happens to existing rows and foreign-key references if the model's key
declarations replace the live ones. The analysis runs in throw-away attached
in-memory schemas; the source database is only read.
"""
import re
import sqlite3
from collections import namedtuple

from peewee import *
from peewee import qesc
from peewee import sort_models

__all__ = ['IndexDiff', 'SchemaDiff', 'diff_models', 'compat_report',
           'CompatReport', 'KeyDiff', 'ParentConflict',
           'ReferenceMismatch', 'IgnoredTable', 'KeyRow', 'MismatchRow']


_IndexDiff = namedtuple('_IndexDiff', (
    'table',
    'name',
    'columns',
    'unique'))

class IndexDiff(_IndexDiff):
    __slots__ = ()

    def display(self, op):
        if self.columns is None:
            return '%s index %s.%s' % (op, self.table, self.name)
        return '%s index %s%s (%s)%s' % (
            op, self.table, '.%s' % self.name if self.name else '',
            ', '.join(self.columns), ' unique' if self.unique else '')


_SchemaDiff = namedtuple('_SchemaDiff', (
    'create_tables',
    'add_columns',
    'drop_columns',
    'add_indexes',
    'drop_indexes'))

class SchemaDiff(_SchemaDiff):
    __slots__ = ()

    def __bool__(self):
        return any(self)

    def __str__(self):
        accum = ['create table %s' % m._meta.table_name
                 for m in self.create_tables]
        accum.extend('add column %s.%s' % (f.model._meta.table_name,
                                           f.column_name)
                     for f in self.add_columns)
        accum.extend('drop column %s.%s' % tc for tc in self.drop_columns)
        accum.extend(idx.display('add') for idx in self.add_indexes)
        accum.extend(idx.display('drop') for idx in self.drop_indexes)
        return '\n'.join(accum)


def _model_indexes(model):
    # Plain indexes as a (columns, unique) signature. Partial and expression
    # indexes carry no signature, just their (deterministic) name.
    plain, named = set(), set()
    for index in model._meta.fields_to_index():
        if not isinstance(index, Index):
            continue  # SQL declarations are out of scope.
        parts = index._expressions
        if index._where is None and all(isinstance(p, Field) for p in parts):
            plain.add((tuple(p.column_name for p in parts),
                       bool(index._unique)))
        elif index._name:
            named.add(index._name)
    return plain, named


def _is_partial(index):
    return bool(index.sql and re.search(r'\)\s*WHERE\s', index.sql, re.I))


def _database_indexes(database, table, schema=None):
    # Every index as name -> (columns, unique) signature, or name -> None
    # when partial / expression. Primary-key indexes are excluded.
    indexes = {}
    for index in database.get_indexes(table, schema):
        if index.name == 'PRIMARY' or index.name.endswith('_pkey') or \
           index.name.startswith('sqlite_autoindex_'):
            continue
        if None in index.columns or _is_partial(index):
            indexes[index.name] = None
        else:
            indexes[index.name] = (tuple(index.columns), bool(index.unique))
    return indexes


def diff_models(database, models):
    """
    Compare the database schema against the given models.

    :return: a `SchemaDiff` (falsy when everything matches).
    """
    create_tables = []
    add_columns, drop_columns = [], []
    add_indexes, drop_indexes = [], []

    tables = {}  # Cache per schema.
    seen = set()
    for model in sort_models(models):
        meta = model._meta
        if getattr(meta, 'extension_module', None):
            continue  # Virtual tables (sqlite fts, etc).
        table, schema = meta.table_name, meta.schema
        if (schema, table) in seen:
            # Multiple models mapped to same table - skip.
            continue

        seen.add((schema, table))
        if schema not in tables:
            tables[schema] = set(database.get_tables(schema))
        if table not in tables[schema]:
            create_tables.append(model)
            continue

        columns = set(c.name for c in database.get_columns(table, schema))
        fields = {field.column_name: field for field in meta.sorted_fields}
        add_columns.extend(field for name, field in fields.items()
                           if name not in columns)
        drop_columns.extend((table, name)
                            for name in sorted(columns - set(fields)))

        # Pair database indexes with declarations: named (partial and
        # expression) indexes by name, plain indexes by signature. Whatever
        # fails to pair is a change. Names pair first, as the database may
        # report a named index (e.g. ts.desc()) as plain.
        plain, named = _model_indexes(model)
        db_indexes = _database_indexes(database, table, schema)
        for name, signature in sorted(db_indexes.items()):
            if name in named:
                named.remove(name)
            elif signature in plain:
                plain.remove(signature)
            elif signature is None:
                drop_indexes.append(IndexDiff(table, name, None, None))
            else:
                cols, unique = signature
                drop_indexes.append(IndexDiff(table, name, cols, unique))

        for name in sorted(named):
            add_indexes.append(IndexDiff(table, name, None, None))
        for cols, unique in sorted(plain):
            add_indexes.append(IndexDiff(table, None, cols, unique))

    return SchemaDiff(create_tables, add_columns, drop_columns,
                      add_indexes, drop_indexes)



# COMPATIBILITY PREFLIGHT.
#
# ``diff_models()`` compares names.  It does not inspect types, affinity,
# collations or key constraints, so a change that reads like column or
# index churn can still collide existing parent rows, or turn a matched
# reference into an orphan, once the model key declarations replace the
# live ones.  ``compat_report()`` answers those questions without writing
# to the source database: source rows are copied into a throw-away
# in-memory SQLite connection, converted through the declarations Peewee
# actually emits, and judged by SQLite itself.

KeyRow = namedtuple('KeyRow', ('rowid', 'key', 'types'))
MismatchRow = namedtuple('MismatchRow', ('rowid', 'key', 'types'))


class KeyDiff(namedtuple('_KeyDiff', (
        'table', 'status', 'live_columns', 'model_columns',
        'live_sql', 'model_sql', 'notes'))):
    """A model primary key compared to the live one it would replace.

    ``status`` is ``'same'``, ``'declaration'`` or ``'incompatible'``.

    * ``'declaration'``: spelling or type name differs, but SQLite's
      storage classes, affinity and comparison rules for existing key
      values are unchanged.
    * ``'incompatible'``: conversion, equality or reference matching for
      existing rows can change.

    ``live_sql`` / ``model_sql`` are normalized key declarations and
    ``notes`` names each concrete difference.  ``live_columns`` and
    ``model_columns`` are in key order.
    """
    __slots__ = ()

    @property
    def compatible(self):
        return self.status != 'incompatible'

    def __str__(self):
        tail = ' (%s)' % '; '.join(self.notes) if self.notes else ''
        return '%s: %s%s' % (self.table, self.status, tail)


class ParentConflict(namedtuple('_ParentConflict', (
        'table', 'columns', 'rows', 'reason'))):
    """Live parent rows that the model key treats as one key.

    ``rows`` holds :class:`KeyRow` for both colliding sides: ``rowid`` is
    the source rowid, ``key`` is the source value before conversion, and
    ``types`` is the SQLite ``typeof()`` of each key part as stored.

    ``reason`` is ``'converted-key-collision'`` when the model's
    conversion makes two source keys equal, or the SQLite error when the
    model's declaration cannot accept a source key (for example a STRICT
    type rejection or a NOT NULL key column).
    """
    __slots__ = ()

    @property
    def rowids(self):
        return [r.rowid for r in self.rows]

    @property
    def keys(self):
        return [r.key for r in self.rows]

    def __str__(self):
        keys = ', '.join('%r (rowid=%r, %s)' % (
            r.key, r.rowid, '/'.join(r.types)) for r in self.rows)
        return 'conflict %s(%s): %s [%s]' % (
            self.table, ', '.join(self.columns), keys, self.reason)


class ReferenceMismatch(namedtuple('_ReferenceMismatch', (
        'child_table', 'child_columns', 'parent_table', 'parent_columns',
        'rows', 'live_missing', 'reason'))):
    """Live child references that do not match the model's parent key.

    ``rows`` holds :class:`MismatchRow` entries: ``rowid`` is the child's
    source rowid (or 1-based position for WITHOUT ROWID tables), ``key``
    its raw key, and ``types`` the stored types.

    ``live_missing`` is true when the live declaration already had no
    parent for that row.  ``reason`` is:

    * ``'orphaned'``: the live key matched and the model key does not.
    * ``'live-orphan'``: the live declaration already had no parent.
    * ``'model-key-missing'``: the model no longer declares a key the live
      foreign key targets, so every live match is lost.
    """
    __slots__ = ()

    @property
    def child_rowids(self):
        return [r.rowid for r in self.rows]

    @property
    def child_keys(self):
        return [r.key for r in self.rows]

    def __str__(self):
        keys = ', '.join('%r (rowid=%r)' % (r.key, r.rowid) for r in self.rows)
        return '%s %s(%s) -> %s(%s): %s' % (
            self.reason, self.child_table, ', '.join(self.child_columns),
            self.parent_table, ', '.join(self.parent_columns), keys)


class IgnoredTable(namedtuple('_IgnoredTable', ('table', 'schema', 'reason'))):
    """A table that was not analyzed, and why."""
    __slots__ = ()


class CompatReport(namedtuple('_CompatReport', (
        'key_diffs', 'parent_conflicts', 'reference_mismatches',
        'ignored_tables', 'schema_diffs', 'warnings'))):
    """Read-only report returned by :func:`compat_report`.

    * ``key_diffs``: :class:`KeyDiff` for each analyzed table whose model
      primary key differs, including spelling-only changes.
    * ``parent_conflicts``: :class:`ParentConflict` entries.
    * ``reference_mismatches``: :class:`ReferenceMismatch` entries.
    * ``ignored_tables``: same-named tables in other schemas, virtual
      tables, tables that do not exist yet.
    * ``schema_diffs``: the ordinary :class:`SchemaDiff`.
    * ``warnings``: limits of the analysis.

    Truthy when a key change is incompatible or when it would introduce a
    conflict or an orphaned reference; spelling-only differences alone
    keep the report falsy.
    """
    __slots__ = ()

    @property
    def conflicts(self):
        return self.parent_conflicts

    @property
    def mismatches(self):
        return self.reference_mismatches

    @property
    def ignored(self):
        return self.ignored_tables

    @property
    def keys(self):
        return self.key_diffs

    @property
    def compatible(self):
        return not bool(self)

    def __bool__(self):
        return bool(
            self.parent_conflicts or
            self.reference_mismatches or
            any(k.status == 'incompatible' for k in self.key_diffs))

    def __str__(self):
        lines = []
        for diff in self.key_diffs:
            if diff.status != 'same':
                lines.append(str(diff))
        lines.extend(str(c) for c in self.parent_conflicts)
        lines.extend(str(m) for m in self.reference_mismatches)
        lines.extend('ignored %s.%s (%s)' % (
            i.schema or 'main', i.table, i.reason)
            for i in self.ignored_tables)
        lines.extend('warning: %s' % w for w in self.warnings)
        if not lines:
            lines.append('keys are compatible.')
        return '\n'.join(lines)


# Specification of one key: its columns and how each stores and compares
# values.  ``pk`` distinguishes a primary key from a unique-key target.
_Spec = namedtuple('_Spec', (
    'columns', 'types', 'collations', 'not_null', 'strict',
    'without_rowid', 'alias', 'pk'))


def _quote(name):
    return '"%s"' % name.replace('"', '""')


def _norm(sql):
    return re.sub(r'\s+', ' ', (sql or '').strip()).upper()


def _field_type(database, field):
    # Peewee's rendered column type (vendor type and modifiers), without
    # NOT NULL / PRIMARY KEY / COLLATE.  Going through ddl_datatype()
    # honors custom Field subclasses as well as the database's field_types
    # mapping.
    ctx = database.get_sql_context()
    node = field.ddl_datatype(ctx)
    if node is None:  # BareField deliberately declares no type.
        return ''
    return ctx.sql(node).query()[0]


def _model_key_fields(meta):
    pk = meta.primary_key
    if pk is False or pk is None:
        return []
    if isinstance(pk, CompositeKey):
        return [meta.fields[name] for name in pk.field_names]
    return [pk]


def _field_affinity(declared_type):
    # SQLite's five affinity rules.
    t = (declared_type or '').upper()
    if 'INT' in t:
        return 'INTEGER'
    if any(s in t for s in ('CHAR', 'CLOB', 'TEXT')):
        return 'TEXT'
    if 'BLOB' in t or not t:
        return 'BLOB'
    if any(s in t for s in ('REAL', 'FLOA', 'DOUB')):
        return 'REAL'
    return 'NUMERIC'


def _declared_affinity(declared_type, strict):
    # In STRICT tables ANY is a distinct storage class with no affinity.
    # Outside STRICT the name ANY matches no affinity rule and therefore
    # gets NUMERIC, just like any other unknown declared type.
    base = re.split(r'[\s(]', (declared_type or '').strip().upper())[0]
    if strict and base == 'ANY':
        return 'NONE'  # No affinity; no conversion.
    return _field_affinity(declared_type)


def _model_spec(database, fields, meta, pk=True):
    types = [_field_type(database, f) for f in fields]
    alias = (pk and len(fields) == 1 and not meta.without_rowid and
             (types[0] or '').upper() == 'INTEGER')
    return _Spec(
        [f.column_name for f in fields], types,
        [(f.collation or 'BINARY').upper() for f in fields],
        [not f.null for f in fields],
        bool(meta.strict_tables), bool(meta.without_rowid), alias, pk)


def _spec_sql(spec):
    key = '(%s)' % ', '.join(
        '%s %s' % (c, t) if t else c
        for c, t in zip(spec.columns, spec.types))
    suffix = ''
    if spec.strict:
        suffix += ' STRICT'
    if spec.without_rowid:
        suffix += ' WITHOUT ROWID'
    return '%s%s%s' % ('PRIMARY KEY' if spec.pk else 'UNIQUE', key, suffix)


def _table_info(database, schema, table):
    return database.execute_sql('PRAGMA "%s".table_info("%s")' % (
        qesc(schema or 'main'), qesc(table))).fetchall()


def _live_key_columns(database, schema, table):
    return [name for _, name in sorted(
        (r[5], r[1]) for r in _table_info(database, schema, table) if r[5])]


def _live_index_collations(database, schema, index_name):
    result = {}
    for xrow in database.execute_sql('PRAGMA "%s".index_xinfo("%s")' % (
            qesc(schema or 'main'), qesc(index_name))).fetchall():
        if xrow[2] is not None and xrow[5]:
            result[xrow[2]] = (xrow[4] or 'BINARY').upper()
    return result


def _live_key_collations(database, schema, table):
    result = {}
    for row in database.execute_sql('PRAGMA "%s".index_list("%s")' % (
            qesc(schema or 'main'), qesc(table))).fetchall():
        if row[3] != 'pk':
            continue
        result.update(_live_index_collations(database, schema, row[1]))
    return result


def _has_pk_index(database, schema, table):
    for row in database.execute_sql('PRAGMA "%s".index_list("%s")' % (
            qesc(schema or 'main'), qesc(table))).fetchall():
        if row[3] == 'pk':
            return True
    return False


def _table_ddl(database, schema, table):
    row = database.execute_sql(
        'SELECT sql FROM "%s".sqlite_master WHERE type=? AND name=?' % (
            qesc(schema or 'main')), ('table', table)).fetchone()
    return row and row[0] or None


def _is_strict(database, schema, table):
    sql = _table_ddl(database, schema, table)
    return bool(sql and re.search(r'\)\s*STRICT\b', sql, re.I))


def _is_without_rowid(database, schema, table):
    sql = _table_ddl(database, schema, table)
    return bool(sql and re.search(r'\bWITHOUT\s+ROWID\b', sql, re.I))


def _live_spec(database, schema, table, columns, pk=True):
    rows = {r[1]: r for r in _table_info(database, schema, table)}
    collations = _live_key_collations(database, schema, table)
    types = [((rows[c][2] if c in rows else '') or '').upper()
             for c in columns]
    alias = (pk and len(columns) == 1 and types[0] == 'INTEGER' and
             not _has_pk_index(database, schema, table))
    return _Spec(
        list(columns), types,
        [collations.get(c, 'BINARY') for c in columns],
        [False] * len(columns),
        _is_strict(database, schema, table),
        _is_without_rowid(database, schema, table), alias, pk)


def _live_unique_spec(database, schema, table, columns):
    # A foreign-key target can be the primary key or another unique index.
    # A rowid-alias primary key has no index, so fall back to the PK.
    live_pk = _live_key_columns(database, schema, table)
    if live_pk == list(columns):
        return _live_spec(database, schema, table, columns, pk=True)

    table_info = {r[1]: r for r in _table_info(database, schema, table)}
    for row in database.execute_sql('PRAGMA "%s".index_list("%s")' % (
            qesc(schema or 'main'), qesc(table))).fetchall():
        if not row[2]:
            continue
        info = database.execute_sql('PRAGMA "%s".index_xinfo("%s")' % (
            qesc(schema or 'main'), qesc(row[1]))).fetchall()
        names = [r[2] for r in sorted(info, key=lambda r: r[0]) if r[5]]
        if set(names) != set(columns) or len(names) != len(columns):
            continue
        colls = {r[2]: (r[4] or 'BINARY').upper() for r in info if r[5]}
        return _Spec(
            list(columns),
            [((table_info[c][2] if c in table_info else '') or '').upper()
             for c in columns],
            [colls.get(c, 'BINARY') for c in columns],
            [False] * len(columns),
            _is_strict(database, schema, table),
            _is_without_rowid(database, schema, table), False,
            row[3] == 'pk')
    return None


def _model_keys(meta):
    # Every key a model declares: the primary key plus unique fields and
    # unique model indexes.  References may target any of them.
    keys = []
    seen = set()
    pk_fields = _model_key_fields(meta)
    if pk_fields:
        keys.append((pk_fields, True))
        seen.add(tuple(f.column_name for f in pk_fields))
    for field in meta.sorted_fields:
        if field.unique and not field.primary_key:
            cols = (field.column_name,)
            if cols not in seen:
                keys.append(([field], False))
                seen.add(cols)
    for index in (meta.indexes or ()):
        if isinstance(index, (list, tuple)) and len(index) == 2:
            names, unique = index
            if not unique:
                continue
            fields = [meta.combined.get(n) for n in names
                      if isinstance(n, str)]
            if fields and all(f is not None for f in fields):
                cols = tuple(f.column_name for f in fields)
                if cols not in seen:
                    keys.append((fields, False))
                    seen.add(cols)
    return keys


def _model_key_for(meta, columns):
    for fields, pk in _model_keys(meta):
        if [f.column_name for f in fields] == list(columns):
            return fields, pk
        if set(f.column_name for f in fields) == set(columns):
            by_name = {f.column_name: f for f in fields}
            return [by_name[c] for c in columns], pk
    return None


def _display_key(values):
    return values[0] if len(values) == 1 else tuple(values)


def _typeof(value):
    if value is None:
        return 'null'
    if isinstance(value, bytes):
        return 'blob'
    if isinstance(value, float):
        return 'real'
    if isinstance(value, int):
        return 'integer'
    return 'text'


def _types_of(values):
    return tuple(_typeof(v) for v in values)


def _source_rows(database, schema, table, columns):
    cols = ', '.join(_quote(c) for c in columns)
    if _is_without_rowid(database, schema, table):
        return list(enumerate(database.execute_sql(
            'SELECT %s FROM "%s"."%s"' % (
                cols, qesc(schema or 'main'), qesc(table))).fetchall(), 1))
    rows = database.execute_sql('SELECT rowid, %s FROM "%s"."%s"' % (
        cols, qesc(schema or 'main'), qesc(table))).fetchall()
    return [(row[0], row[1:]) for row in rows]


class _Scratch(object):
    """Throw-away SQLite connection for all conversion and matching."""

    def __init__(self, database):
        self.conn = sqlite3.connect(':memory:', isolation_level=None)
        self._counter = 0
        for name, fn in getattr(database, '_collations', {}).items():
            try:
                self.conn.create_collation(name, fn)
            except Exception:
                pass

    def name(self, stem):
        self._counter += 1
        return '_pw_%d_%s' % (self._counter, stem)

    def create(self, name, defs, strict=False):
        suffix = ' STRICT' if strict else ''
        self.conn.execute('CREATE TABLE %s (%s)%s' % (
            _quote(name), ', '.join(defs), suffix))

    def execute(self, sql, params=()):
        return self.conn.execute(sql, params)

    def close(self):
        self.conn.close()


def _insert_rows(scratch, table, columns, rows):
    if not rows:
        return
    width = len(columns) + 1
    chunk = max(1, 900 // width)
    cols = ', '.join(['__pw_src'] + [_quote(c) for c in columns])
    for start in range(0, len(rows), chunk):
        batch = rows[start:start + chunk]
        values = ', '.join('(%s)' % ', '.join('?' * width) for _ in batch)
        flat = [v for row in batch for v in row]
        scratch.execute('INSERT INTO %s (%s) VALUES %s' % (
            _quote(table), cols, values), tuple(flat))


def _select_key_values(scratch, table, columns):
    cols = ', '.join('"%s"' % c for c in columns)
    return [(r[0], tuple(r[1:])) for r in scratch.execute(
        'SELECT __pw_src, %s FROM %s ORDER BY __pw_src' % (
            cols, _quote(table))).fetchall()]


class _KeyAnalysis(object):
    def __init__(self, model, fields, pk):
        self.model = model
        self.meta = model._meta
        self.table = self.meta.table_name
        self.schema = self.meta.schema or 'main'
        self.fields = list(fields)
        self.columns = [f.column_name for f in self.fields]
        self.spec = None
        self.candidate = None
        self.rows = []
        self.converted = []
        self.conflicts = []
        self.ddl_error = None
        self.candidate = None


def _exact_key_table(scratch, name, database, fields, pk, meta):
    # Peewee's own column DDL for the key columns, with its key clause.
    # Using field.ddl() keeps NOT NULL, COLLATE, modifiers and constraints
    # exactly as Peewee would emit them.  A field declared primary_key has
    # its own PRIMARY KEY clause; drop it and re-add the key as a table
    # constraint so the synthetic source id can remain the row identifier.
    defs = ['"__pw_src" INTEGER']
    for field in fields:
        clone = field.clone()
        clone.primary_key = False
        clone.unique = False
        clone.index = False
        clone.constraints = None
        ctx = database.get_sql_context()
        rendered = ctx.sql(clone.ddl(ctx)).query()[0]
        rendered = re.sub(r'\s+PRIMARY KEY\b(?!\s*\()', '', rendered,
                          flags=re.I)
        defs.append(rendered)
    keyword = 'PRIMARY KEY' if pk else 'UNIQUE'
    defs.append('%s (%s)' % (keyword, ', '.join(_quote(f.column_name)
                                                 for f in fields)))
    scratch.create(name, defs, strict=bool(meta.strict_tables))


def _alias_key_table(scratch, name, database, fields, meta):
    # A rowid-alias key is declared inline: "<column>" INTEGER PRIMARY KEY.
    # Only that exact spelling gives the no-affinity, NULL-assigning
    # behavior of the model key.
    field = fields[0]
    clone = field.clone()
    clone.primary_key = True
    clone.unique = False
    clone.index = False
    clone.constraints = None
    ctx = database.get_sql_context()
    rendered = ctx.sql(clone.ddl(ctx)).query()[0]
    scratch.create(name, [rendered])


def _insert_alias_rows(scratch, table, column, rows):
    sql = 'INSERT INTO %s (%s) VALUES (?)' % (_quote(table), _quote(column))
    scratch.conn.executemany(sql, [(values[0],) for _, values in rows])


def _analyze_key(database, scratch, model, fields, pk):
    meta = model._meta
    analysis = _KeyAnalysis(model, fields, pk)
    analysis.spec = _model_spec(database, fields, meta, pk=pk)
    analysis.columns = [f.column_name for f in fields]

    # Raw copy: BLOB affinity preserves the source's exact storage class;
    # the synthetic id identifies each source row.
    raw = scratch.name('raw')
    defs = ['"__pw_src" INTEGER PRIMARY KEY']
    defs.extend('"%s" BLOB' % c for c in analysis.columns)
    scratch.create(raw, defs)
    rows = _source_rows(database, analysis.schema, analysis.table,
                        analysis.columns)
    analysis.rows = rows
    scratch.execute('BEGIN')
    try:
        _insert_rows(scratch, raw, analysis.columns,
                     [(i,) + tuple(v) for i, v in rows])
        scratch.execute('COMMIT')
    except sqlite3.DatabaseError:
        scratch.execute('ROLLBACK')
        raise
    # Conversion copy: Peewee's type and collation for the key columns,
    # without NOT NULL or the key clause, so the whole batch converts even
    # when the model's key would collide.  STRICT still applies.
    conv = scratch.name('conv')
    defs = ['"__pw_src" INTEGER PRIMARY KEY']
    for field, declared, coll in zip(fields, analysis.spec.types,
                                     analysis.spec.collations):
        parts = ['"%s"' % field.column_name]
        if declared:
            parts.append(declared)
        if coll != 'BINARY':
            parts.append('COLLATE %s' % coll)
        defs.append(' '.join(parts))
    try:
        scratch.create(conv, defs, strict=analysis.spec.strict)
    except sqlite3.DatabaseError as exc:
        # The model's own DDL is invalid (for example a VARCHAR in a
        # STRICT table).  Peewee cannot create it either, so report the
        # error instead of pretending to analyze conversions.
        analysis.ddl_error = str(exc).replace(conv, '<scratch>')
        return analysis
    scratch.execute('BEGIN')
    try:
        _insert_rows(scratch, conv, analysis.columns,
                     [(i,) + tuple(v) for i, v in rows])
        scratch.execute('COMMIT')
        conversion_error = None
    except sqlite3.DatabaseError as exc:
        scratch.execute('ROLLBACK')
        conversion_error = str(exc)
    analysis.converted = _select_key_values(scratch, conv,
                                            analysis.columns)
    by_id = dict((src_id, values) for src_id, values in rows)
    converted_by_id = dict((src_id, values)
                           for src_id, values in analysis.converted)

    # Exact model key: the batch insert is the authoritative test.  A
    # success means no conflicts, even if grouping might disagree on an
    # edge case; a failure is explained below.  A model key that is an
    # INTEGER PRIMARY KEY rowid alias has no uniqueness rule of its own
    # (NULL values are assigned), so the converted batch grouping is
    # authoritative in that case.
    key_table = scratch.name('key')
    alias = analysis.spec.alias
    try:
        if alias:
            _alias_key_table(scratch, key_table, database, fields, meta)
        else:
            _exact_key_table(scratch, key_table, database, fields, pk,
                             meta)
    except sqlite3.DatabaseError as exc:
        analysis.ddl_error = str(exc).replace(key_table, '<scratch>')
        return analysis
    scratch.execute('BEGIN')
    try:
        if alias:
            _insert_alias_rows(scratch, key_table, fields[0].column_name,
                               analysis.converted)
        else:
            _insert_rows(scratch, key_table, analysis.columns,
                         [(i,) + tuple(v) for i, v in rows])
        scratch.execute('COMMIT')
        key_error = None
    except sqlite3.DatabaseError as exc:
        scratch.execute('ROLLBACK')
        key_error = str(exc)

    if key_error is None and not analysis.spec.alias:
        analysis.candidate = conv
        return analysis

    # Name the collisions from the converted batch: every group of two or
    # more is a set of source keys the model's equality treats as one.
    groups = {}
    for src_id, values in analysis.converted:
        if any(v is None for v in values):
            continue  # SQLite: NULL key parts never conflict.
        groups.setdefault(tuple(values), []).append(src_id)
    reported = set()
    for key, src_ids in sorted(groups.items(),
                               key=lambda kv: (repr(kv[0]), kv[1])):
        if len(src_ids) < 2:
            continue
        conflict_rows = []
        for src_id in src_ids:
            values = by_id.get(src_id)
            conflict_rows.append(KeyRow(
                src_id, _display_key(values), _types_of(values)))
            reported.add(src_id)
        analysis.conflicts.append(ParentConflict(
            analysis.table, analysis.columns, conflict_rows,
            'converted-key-collision'))

    if key_error is None:
        # A rowid alias accepts every converted key; the grouping above is
        # the only possible source of conflicts.
        analysis.candidate = conv
        return analysis

    # Any remaining failure is a declaration error (STRICT type, NOT NULL,
    # rowid datatype).  Retry single rows only to name the offending
    # source key; the batch already proved incompatibility.
    for src_id, values in rows:
        if src_id in reported:
            continue
        converted = converted_by_id.get(src_id, tuple(values))
        scratch.execute('SAVEPOINT one_row')
        try:
            if alias:
                _insert_alias_rows(scratch, key_table,
                                   fields[0].column_name,
                                   [(src_id, tuple(converted))])
            else:
                _insert_rows(scratch, key_table, analysis.columns,
                             [(src_id,) + tuple(converted)])
            scratch.execute('RELEASE one_row')
        except sqlite3.DatabaseError as exc:
            scratch.execute('ROLLBACK TO one_row')
            scratch.execute('RELEASE one_row')
            reported.add(src_id)
            reason = str(exc).replace(key_table, '<model key>')
            reason = ' '.join(reason.split())
            analysis.conflicts.append(ParentConflict(
                analysis.table, analysis.columns,
                [KeyRow(src_id, _display_key(values),
                        _types_of(values))], reason))

    # A rejected key has no corresponding parent row in the model.  Build a
    # candidate parent table with only the rows the model key admits, so
    # references that pointed at a rejected key are correctly reported as
    # lost.
    analysis.candidate = scratch.name('candidate')
    defs = ['"__pw_src" INTEGER PRIMARY KEY']
    for field, declared, coll in zip(fields, analysis.spec.types,
                                     analysis.spec.collations):
        parts = ['"%s"' % field.column_name]
        if declared:
            parts.append(declared)
        if coll != 'BINARY':
            parts.append('COLLATE %s' % coll)
        defs.append(' '.join(parts))
    scratch.create(analysis.candidate, defs,
                   strict=analysis.spec.strict)
    for src_id, values in analysis.converted:
        if src_id in reported:
            continue
        _insert_rows(scratch, analysis.candidate, analysis.columns,
                     [(src_id,) + tuple(values)])
    return analysis


def _key_notes(live_spec, model_spec):
    notes = []
    if live_spec.columns != model_spec.columns:
        notes.append('key columns %r -> %r' % (
            live_spec.columns, model_spec.columns))
        return notes
    for idx, column in enumerate(live_spec.columns):
        live_aff = _declared_affinity(live_spec.types[idx],
                                      live_spec.strict)
        model_aff = _declared_affinity(model_spec.types[idx],
                                       model_spec.strict)
        if live_aff != model_aff:
            notes.append('%s: affinity %s -> %s (%r -> %r)' % (
                column, live_aff, model_aff, live_spec.types[idx],
                model_spec.types[idx]))
        elif _norm(live_spec.types[idx]) != _norm(model_spec.types[idx]):
            notes.append('%s: declared type %r -> %r (same %s affinity)' % (
                column, live_spec.types[idx], model_spec.types[idx],
                live_aff))
        if live_spec.collations[idx] != model_spec.collations[idx]:
            notes.append('%s: collation %s -> %s' % (
                column, live_spec.collations[idx],
                model_spec.collations[idx]))
    if live_spec.alias != model_spec.alias:
        if live_spec.alias:
            notes.append('%s: live INTEGER PRIMARY KEY aliases rowid; model '
                         'key is a real key' % live_spec.columns[0])
        else:
            notes.append('%s: live key is a real key; model INTEGER PRIMARY '
                         'KEY aliases rowid' % live_spec.columns[0])
    if live_spec.strict != model_spec.strict:
        notes.append('STRICT %s -> %s' % (live_spec.strict,
                                          model_spec.strict))
    if live_spec.without_rowid != model_spec.without_rowid:
        notes.append('WITHOUT ROWID %s -> %s' % (
            live_spec.without_rowid, model_spec.without_rowid))
    return notes


def _key_status(live_spec, model_spec, notes):
    if not notes:
        return 'same'
    if live_spec.columns != model_spec.columns:
        return 'incompatible'
    for idx in range(len(live_spec.columns)):
        if _declared_affinity(live_spec.types[idx],
                              live_spec.strict) != \
           _declared_affinity(model_spec.types[idx], model_spec.strict):
            return 'incompatible'
        if live_spec.collations[idx] != model_spec.collations[idx]:
            return 'incompatible'
    # Alias, STRICT and WITHOUT ROWID change how future values are chosen
    # or which values are accepted, but existing key values keep their
    # storage class and comparison rules.
    return 'declaration'


def _scratch_key_table(scratch, name, spec):
    defs = ['"__pw_src" INTEGER']
    for column, declared, coll, not_null in zip(
            spec.columns, spec.types, spec.collations, spec.not_null):
        parts = ['"%s"' % column]
        if declared:
            parts.append(declared)
        if not_null:
            parts.append('NOT NULL')
        if coll != 'BINARY':
            parts.append('COLLATE %s' % coll)
        defs.append(' '.join(parts))
    keyword = 'PRIMARY KEY' if spec.pk else 'UNIQUE'
    defs.append('%s (%s)' % (keyword, ', '.join(_quote(c)
                                                 for c in spec.columns)))
    scratch.create(name, defs, strict=spec.strict)


def _copy_key_rows(scratch, name, columns, rows):
    scratch.execute('BEGIN')
    try:
        _insert_rows(scratch, name, columns,
                     [(i,) + tuple(v) for i, v in rows])
        scratch.execute('COMMIT')
    except sqlite3.DatabaseError as exc:
        scratch.execute('ROLLBACK')
        return str(exc)
    return None


def _match_ids(scratch, child_rows, parent_table, parent_columns):
    # A foreign-key lookup is an indexed probe of the parent with the
    # child's value bound as a parameter.  That is how SQLite applies the
    # *parent* column's affinity and collation to the child value; a plain
    # two-column ``=`` comparison would not.  NULL key parts never match.
    conds = ' AND '.join('"%s" = ?' % p for p in parent_columns)
    sql = 'SELECT 1 FROM %s WHERE %s LIMIT 1' % (_quote(parent_table), conds)
    matched = set()
    for src_id, values in child_rows:
        if any(v is None for v in values):
            continue
        if scratch.execute(sql, tuple(values)).fetchone():
            matched.add(src_id)
    return matched


def _copy_child(scratch, database, schema, table, columns):
    name = scratch.name('child')
    defs = ['"__pw_src" INTEGER PRIMARY KEY']
    defs.extend('"%s" BLOB' % c for c in columns)
    scratch.create(name, defs)
    rows = _source_rows(database, schema, table, columns)
    scratch.execute('BEGIN')
    try:
        _insert_rows(scratch, name, columns,
                     [(i,) + tuple(v) for i, v in rows])
        scratch.execute('COMMIT')
    except sqlite3.DatabaseError:
        scratch.execute('ROLLBACK')
        raise
    return name, rows


def _reference_mismatches(database, scratch, models, analyses):
    by_parent = {}
    for model in models:
        meta = model._meta
        by_parent[(meta.schema or 'main', meta.table_name)] = model

    mismatches, warnings = [], []
    for (schema, parent_table), parent_model in sorted(by_parent.items()):
        parent_meta = parent_model._meta
        for child_table in database.get_tables(schema):
            # Group the pragma rows by foreign-key id so composite keys
            # keep their position order.
            raw_fks = database.execute_sql(
                'PRAGMA "%s".foreign_key_list("%s")' % (
                    qesc(schema), qesc(child_table))).fetchall()
            grouped = {}
            for row in raw_fks:
                fk_id, seq, ref_table, child_col, parent_col = row[:5]
                if ref_table != parent_table:
                    continue
                grouped.setdefault(fk_id, []).append(
                    (seq, child_col, parent_col))
            for fk_id, pairs in sorted(grouped.items()):
                pairs.sort()
                child_columns = [c for _, c, _ in pairs]
                parent_columns = [p for _, _, p in pairs]
                if any(p is None for p in parent_columns):
                    parent_columns = _live_key_columns(
                        database, schema, parent_table)
                    if len(parent_columns) != len(child_columns):
                        continue

                match = _model_key_for(parent_meta, parent_columns)
                child_name, child_rows = _copy_child(
                    scratch, database, schema, child_table, child_columns)
                child_by_id = dict((i, v) for i, v in child_rows)

                if match is None:
                    # The model no longer declares the referenced key, so
                    # every live match loses its parent.
                    live_spec = _live_unique_spec(
                        database, schema, parent_table, parent_columns)
                    if live_spec is None:
                        warnings.append(
                            '%s -> %s(%s): live key not found' % (
                                child_table, parent_table,
                                ', '.join(parent_columns)))
                        continue
                    live_parent = scratch.name('live_parent')
                    _scratch_key_table(scratch, live_parent, live_spec)
                    source = _source_rows(database, schema, parent_table,
                                          parent_columns)
                    error = _copy_key_rows(scratch, live_parent,
                                           parent_columns, source)
                    if error:
                        warnings.append(
                            '%s -> %s: live parent copy failed: %s' % (
                                child_table, parent_table, error))
                        continue
                    live_matches = _match_ids(
                        scratch, child_rows, live_parent, parent_columns)
                    rows = []
                    for src_id in sorted(live_matches):
                        values = child_by_id[src_id]
                        rows.append(MismatchRow(
                            src_id, _display_key(values),
                            _types_of(values)))
                    if rows:
                        mismatches.append(ReferenceMismatch(
                            child_table, child_columns, parent_table,
                            parent_columns, rows, False,
                            'model-key-missing'))
                    continue

                fields, pk = match
                key = (schema, parent_table, tuple(parent_columns))
                analysis = analyses.get(key)
                if analysis is None:
                    analysis = _analyze_key(database, scratch,
                                            parent_model, fields, pk)
                    if analysis.ddl_error:
                        warnings.append('%s: model DDL is invalid: %s' % (
                            parent_table, analysis.ddl_error))
                        continue
                    analyses[key] = analysis

                live_spec = _live_unique_spec(
                    database, schema, parent_table, parent_columns)
                if live_spec is None:
                    warnings.append(
                        '%s -> %s(%s): live key not found' % (
                            child_table, parent_table,
                            ', '.join(parent_columns)))
                    continue
                live_parent = scratch.name('live_parent')
                _scratch_key_table(scratch, live_parent, live_spec)
                source = _source_rows(database, schema, parent_table,
                                      parent_columns)
                error = _copy_key_rows(scratch, live_parent,
                                       parent_columns, source)
                if error:
                    warnings.append(
                        '%s -> %s: live parent copy failed: %s' % (
                            child_table, parent_table, error))
                    continue

                live_matches = _match_ids(
                    scratch, child_rows, live_parent, parent_columns)
                model_matches = _match_ids(
                    scratch, child_rows, analysis.candidate,
                    analysis.columns)

                orphaned, live_orphan = [], []
                for src_id, values in child_rows:
                    if any(v is None for v in values):
                        # A foreign key with any NULL part is satisfied;
                        # it is not a mismatch.
                        continue
                    in_live = src_id in live_matches
                    in_model = src_id in model_matches
                    if in_live and not in_model:
                        orphaned.append(MismatchRow(
                            src_id, _display_key(values),
                            _types_of(values)))
                    elif not in_live and not in_model:
                        live_orphan.append(MismatchRow(
                            src_id, _display_key(values),
                            _types_of(values)))
                if orphaned:
                    mismatches.append(ReferenceMismatch(
                        child_table, child_columns, parent_table,
                        parent_columns, orphaned, False, 'orphaned'))
                if live_orphan:
                    mismatches.append(ReferenceMismatch(
                        child_table, child_columns, parent_table,
                        parent_columns, live_orphan, True, 'live-orphan'))
    return mismatches, warnings


def _attached_schemas(database):
    rows = database.execute_sql('PRAGMA database_list').fetchall()
    return [r[1] for r in rows]


def compat_report(database, models):
    """Compare live keys and references against the models, read-only.

    The source database is never written.  Rows are copied into a scratch
    in-memory SQLite connection; the model's key declarations are rendered
    exactly as Peewee would create them; and SQLite decides conversion,
    key collisions and reference matching.

    The report distinguishes changes that only affect the declaration
    (the same values compare and match identically) from changes that make
    existing parent keys collide or existing child references orphans.

    :param database: an open :class:`~peewee.SqliteDatabase`.
    :param models: model classes (the input to :func:`diff_models`).
    :return: a :class:`CompatReport`.
    """
    if not isinstance(database, SqliteDatabase):
        raise NotSupportedError(
            'compat_report() currently supports SQLite databases only.')

    models = list(models)
    schema_diffs = diff_models(database, models)
    key_diffs, conflicts, mismatches = [], [], []
    ignored, warnings = [], []
    analyses = {}

    scratch = _Scratch(database)
    try:
        schemas = _attached_schemas(database)
        seen = set()
        for model in sort_models(models):
            meta = model._meta
            if getattr(meta, 'extension_module', None):
                ignored.append(IgnoredTable(
                    meta.table_name, meta.schema, 'virtual table'))
                continue
            schema = meta.schema or 'main'
            table = meta.table_name
            if (schema, table) in seen:
                continue
            seen.add((schema, table))

            if table not in database.get_tables(schema):
                ignored.append(IgnoredTable(
                    table, schema, 'table does not exist'))
                continue

            # A same-named table in another attached schema is not a
            # substitute for the model's schema.  Say so explicitly, so a
            # clean copy in main cannot be mistaken for compatibility.
            for other in schemas:
                if other == schema or other in ('temp',):
                    continue
                if table in database.get_tables(other):
                    ignored.append(IgnoredTable(
                        table, other,
                        'same name in another schema; model binds %s' %
                        schema))

            key_fields = _model_key_fields(meta)
            if not key_fields:
                warnings.append('%s.%s has no model primary key' % (
                    schema, table))
                continue

            analysis = _analyze_key(database, scratch, model, key_fields,
                                    pk=True)
            if analysis.ddl_error:
                live_columns = _live_key_columns(database, schema, table)
                message = 'model DDL is invalid: %s' % analysis.ddl_error
                key_diffs.append(KeyDiff(
                    table, 'incompatible', live_columns,
                    analysis.columns, _table_ddl(database, schema, table),
                    None, [message]))
                warnings.append('%s.%s %s' % (schema, table, message))
                continue
            analyses[(schema, table, tuple(analysis.columns))] = analysis
            conflicts.extend(analysis.conflicts)

            live_columns = _live_key_columns(database, schema, table)
            if not live_columns:
                warnings.append('%s.%s has no live primary key' % (
                    schema, table))
                continue
            live_spec = _live_spec(database, schema, table, live_columns)
            notes = _key_notes(live_spec, analysis.spec)
            status = _key_status(live_spec, analysis.spec, notes)
            if analysis.conflicts and status != 'incompatible':
                # Existing key values cannot be carried over even though
                # the declarations look equivalent for storable values.
                status = 'incompatible'
                notes.append('existing key rows are rejected by the model '
                             'declaration')
            key_diffs.append(KeyDiff(
                table, status, live_columns, analysis.columns,
                _spec_sql(live_spec), _spec_sql(analysis.spec), notes))

        ref_mismatches, ref_warnings = _reference_mismatches(
            database, scratch, models, analyses)
        mismatches.extend(ref_mismatches)
        warnings.extend(ref_warnings)
    finally:
        scratch.close()

    return CompatReport(key_diffs, conflicts, mismatches, ignored,
                        schema_diffs, warnings)
