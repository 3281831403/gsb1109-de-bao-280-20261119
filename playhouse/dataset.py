import base64
import csv
import datetime
import json
import operator
import uuid
from decimal import Decimal
from functools import reduce
from urllib.parse import urlparse

from peewee import *
from peewee import _StringField
from playhouse.db_url import connect
from playhouse.migrate import migrate
from playhouse.migrate import SchemaMigrator
from playhouse.reflection import Introspector


class DataImportError(ValueError):
    """Raised when an imported row cannot be stored.

    The exception carries the source location so callers can point at the
    offending record: ``row_number`` is the 1-based logical row (header and
    blank lines excluded), ``line_number`` is the physical line in a CSV file
    (``None`` for JSON), and ``column`` names the field that failed.

    Conversion errors raised by a field (e.g. ``decimal.InvalidOperation``)
    keep their original type; the same attributes are attached to them.
    """
    def __init__(self, message, table=None, format=None, row_number=None,
                 line_number=None, column=None, value=None, cause=None):
        super(DataImportError, self).__init__(message)
        self.table = table
        self.format = format
        self.row_number = self.row = self.row_num = row_number
        self.line_number = self.line = self.lineno = line_number
        self.column = self.column_name = self.field = column
        self.value = value
        self.cause = cause

    def location(self):
        if self.row_number is None:
            return None
        location = 'row %s' % self.row_number
        if self.line_number is not None:
            location += ' (line %s)' % self.line_number
        if self.column is not None:
            location += ', column %r' % self.column
        return location

    def __str__(self):
        message = super(DataImportError, self).__str__()
        location = self.location()
        if location and location not in message:
            return '%s (%s)' % (message, location)
        return message


def _locate_error(exc, table, format, row_number, line_number=None,
                  column=None, value=None):
    """Return an error with import-source coordinates attached.

    Conversion errors (e.g. ``decimal.InvalidOperation``) keep their original
    type; the coordinates are added as attributes and to the message.
    """
    if isinstance(exc, DataImportError):
        if exc.table is None:
            exc.table = table
        if exc.format is None:
            exc.format = format
        if exc.row_number is None:
            exc.row_number = exc.row = exc.row_num = row_number
        if exc.line_number is None:
            exc.line_number = exc.line = exc.lineno = line_number
        if exc.column is None:
            exc.column = exc.column_name = exc.field = column
        return exc

    try:
        exc.table = table
        exc.format = format
        exc.row_number = exc.row = exc.row_num = row_number
        exc.line_number = exc.line = exc.lineno = line_number
        exc.column = exc.column_name = exc.field = column
        exc.value = value
    except Exception:
        pass

    if row_number is not None and not getattr(exc, '_dataset_location', None):
        location = 'row %s' % row_number
        if line_number is not None:
            location += ' (line %s)' % line_number
        if column is not None:
            location += ', column %r' % column
        try:
            exc._dataset_location = location
        except Exception:
            pass
        # Include the location in the message for exceptions whose visible
        # string comes from a single positional argument.
        try:
            if len(exc.args) == 1:
                exc.args = ('%s (%s)' % (exc.args[0], location),)
        except Exception:
            pass
        if hasattr(exc, 'add_note'):
            exc.add_note('Error importing %s from %s at %s.' % (
                table, format, location))
    return exc


class DataSet(object):
    def __init__(self, url, include_views=False, **kwargs):
        if isinstance(url, Database):
            self._database = url
            self._database_path = self._database.database
        else:
            parse_result = urlparse(url)
            self._database_path = parse_result.path[1:]

            # Connect to the database.
            self._database = connect(url)

        # Open a connection if one does not already exist.
        self._database.connect(reuse_if_open=True)

        # Introspect the database and generate models.
        self._introspector = Introspector.from_database(self._database)
        self._include_views = include_views
        self._model_kwargs = kwargs
        self._models = self._introspector.generate_models(
            skip_invalid=True,
            literal_column_names=True,
            include_views=self._include_views,
            **self._model_kwargs)
        self._migrator = SchemaMigrator.from_database(self._database)

        class BaseModel(Model):
            class Meta:
                database = self._database
        self._base_model = BaseModel
        self._export_formats = self.get_export_formats()
        self._import_formats = self.get_import_formats()
        # Table name -> (enclosing transaction, pre-import model). Used to
        # reconcile the cached model if a caller's transaction is rolled-back
        # after an atomic import added columns inside it.
        self._pending_checks = {}

    def __repr__(self):
        return '<DataSet: %s>' % self._database_path

    def get_export_formats(self):
        return {
            'csv': CSVExporter,
            'json': JSONExporter,
            'tsv': TSVExporter}

    def get_import_formats(self):
        return {
            'csv': CSVImporter,
            'json': JSONImporter,
            'tsv': TSVImporter}

    def __getitem__(self, table):
        if table not in self._models and table in self.tables:
            self.update_cache(table)
        self._resolve_pending(table)
        return Table(self, table, self._models.get(table))

    def _resolve_pending(self, table):
        pending = self._pending_checks.get(table)
        if pending is None:
            return

        transactions, fallback = pending
        active = self._database._state.transactions
        if all(txn in active for txn in transactions):
            return  # Every enclosing transaction is still active.

        del self._pending_checks[table]
        model = self._models.get(table)
        if table not in self.tables:
            # The enclosing transaction rolled the table itself away.
            self._models.pop(table, None)
            return

        try:
            db_columns = set(column.name
                             for column in self._database.get_columns(table))
        except Exception:
            self._refresh_table_cache(table, fallback)
            return

        if model is not None:
            model_columns = set(field.column_name
                                for field in model._meta.sorted_fields)
        else:
            model_columns = set()

        if model_columns != db_columns:
            # An enclosing transaction may have committed (columns present),
            # or rolled-back (columns gone). Re-introspect to match the table.
            self._refresh_table_cache(table, fallback)

    @property
    def tables(self):
        tables = self._database.get_tables()
        if self._include_views:
            tables += self.views
        return tables

    @property
    def views(self):
        return [v.name for v in self._database.get_views()]

    def __contains__(self, table):
        return table in self.tables

    def connect(self, reuse_if_open=False):
        self._database.connect(reuse_if_open=reuse_if_open)

    def close(self):
        self._database.close()

    def update_cache(self, table=None):
        if table:
            dependencies = [table]
            if table in self._models:
                model_class = self._models[table]
                dependencies.extend([
                    related._meta.table_name for _, related, _ in
                    model_class._meta.model_graph()])
            else:
                dependencies.extend(self.get_table_dependencies(table))
        else:
            dependencies = None  # Update all tables.
            self._models = {}
        updated = self._introspector.generate_models(
            skip_invalid=True,
            table_names=dependencies,
            literal_column_names=True,
            include_views=self._include_views,
            **self._model_kwargs)
        self._models.update(updated)

    def get_table_dependencies(self, table):
        stack = [table]
        accum = []
        seen = set()
        while stack:
            table = stack.pop()
            for fk_meta in self._database.get_foreign_keys(table):
                dest = fk_meta.dest_table
                if dest not in seen:
                    seen.add(dest)
                    stack.append(dest)
                    accum.append(dest)
        return accum

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if not self._database.is_closed():
            self.close()

    def query(self, sql, params=None):
        return self._database.execute_sql(sql, params)

    def transaction(self):
        return self._database.atomic()

    def _check_arguments(self, filename, file_obj, format, format_dict):
        if filename and file_obj:
            raise ValueError('file is over-specified. Please use either '
                             'filename or file_obj, but not both.')
        if not filename and not file_obj:
            raise ValueError('A filename or file-like object must be '
                             'specified.')
        if format not in format_dict:
            valid_formats = ', '.join(sorted(format_dict.keys()))
            raise ValueError('Unsupported format "%s". Use one of %s.' % (
                format, valid_formats))

    def freeze(self, query, format='csv', filename=None, file_obj=None,
               encoding='utf8', iso8601_datetimes=False, base64_bytes=False,
               **kwargs):
        self._check_arguments(filename, file_obj, format, self._export_formats)
        if filename:
            file_obj = open(filename, 'w', encoding=encoding)

        exporter = self._export_formats[format](
            query,
            iso8601_datetimes=iso8601_datetimes,
            base64_bytes=base64_bytes)

        exporter.export(file_obj, **kwargs)

        if filename:
            file_obj.close()

    def _refresh_table_cache(self, table, fallback=None):
        try:
            if table not in self.tables:
                self._models.pop(table, None)
                return
            if fallback is not None:
                # Seed update_cache() with the pre-import model so its
                # dependent tables are re-introspected too.
                self._models[table] = fallback
            self.update_cache(table)
        except Exception:
            # Introspection may be unavailable. Keep (or restore) the model
            # from before the import rather than leaving one that describes
            # columns the table does not have.
            if fallback is not None:
                self._models[table] = fallback
            else:
                self._models.pop(table, None)

    def _thaw_importer(self, table, format, strict, iso8601_datetimes,
                       base64_bytes, atomic=False):
        importer = self._import_formats[format](
            self[table],
            strict=strict,
            iso8601_datetimes=iso8601_datetimes,
            base64_bytes=base64_bytes)
        importer.atomic = atomic
        return importer

    def thaw(self, table, format='csv', filename=None, file_obj=None,
             strict=False, encoding='utf8', iso8601_datetimes=False,
             base64_bytes=False, atomic=False, **kwargs):
        self._check_arguments(filename, file_obj, format, self._import_formats)
        if filename:
            file_obj = open(filename, 'r', encoding=encoding)

        args = (table, format, strict, iso8601_datetimes, base64_bytes)
        try:
            if atomic:
                # If the caller already has a transaction, atomic() creates a
                # savepoint, so a failed import is undone without committing or
                # rolling-back the caller's work. Any table/column creation is
                # inside the same savepoint.
                fallback = self._models.get(table)
                newly_created = table not in self.tables
                enclosing = list(self._database._state.transactions)
                try:
                    with self._database.atomic():
                        importer = self._thaw_importer(*args, atomic=True)
                        count = importer.load(file_obj, **kwargs)
                except Exception:
                    if not newly_created:
                        self._refresh_table_cache(table, fallback)
                    else:
                        self._models.pop(table, None)
                    raise

                if enclosing:
                    # The import's DDL is only durable once the caller's
                    # transaction commits. Remember the pre-import model so
                    # a later caller rollback can be reconciled on next use.
                    self._pending_checks[table] = (enclosing, fallback)
            else:
                importer = self._thaw_importer(*args)
                count = importer.load(file_obj, **kwargs)
        finally:
            if filename:
                file_obj.close()

        return count


class Table(object):
    def __init__(self, dataset, name, model_class):
        self.dataset = dataset
        self.name = name
        if model_class is None:
            model_class = self._create_model()
            model_class.create_table()
            self.dataset._models[name] = model_class

    @property
    def model_class(self):
        if self.dataset._pending_checks:
            self.dataset._resolve_pending(self.name)
        return self.dataset._models[self.name]
    def __repr__(self):
        return '<Table: %s>' % self.name

    def __len__(self):
        return self.find().count()

    def __iter__(self):
        return iter(self.find().iterator())

    def _create_model(self):
        class Meta:
            table_name = self.name
        return type(
            str(self.name),
            (self.dataset._base_model,),
            {'Meta': Meta})

    def create_index(self, columns, unique=False):
        index = ModelIndex(self.model_class, columns, unique=unique)
        self.model_class.add_index(index)
        self.dataset._database.execute(index)

    def _guess_field_type(self, value):
        if isinstance(value, str):
            return TextField
        if isinstance(value, (datetime.date, datetime.datetime)):
            return DateTimeField
        elif value is True or value is False:
            return BooleanField
        elif isinstance(value, int):
            return IntegerField
        elif isinstance(value, float):
            return FloatField
        elif isinstance(value, Decimal):
            return DecimalField
        return TextField

    @property
    def columns(self):
        return [f.name for f in self.model_class._meta.sorted_fields]

    def _migrate_new_columns(self, data):
        new_keys = set(data) - set(self.model_class._meta.fields)
        new_keys -= set(self.model_class._meta.columns)
        if new_keys:
            operations = []
            for key in new_keys:
                field_class = self._guess_field_type(data[key])
                field = field_class(null=True)
                operations.append(
                    self.dataset._migrator.add_column(self.name, key, field))
                field.bind(self.model_class, key)

            migrate(*operations)

            self.dataset.update_cache(self.name)

    def __getitem__(self, item):
        try:
            return self.model_class[item]
        except self.model_class.DoesNotExist:
            pass

    def __setitem__(self, item, value):
        if not isinstance(value, dict):
            raise ValueError('Table.__setitem__() value must be a dict')

        pk = self.model_class._meta.primary_key
        value[pk.name] = item

        try:
            with self.dataset.transaction() as txn:
                self.insert(**value)
        except IntegrityError:
            self.dataset.update_cache(self.name)
            self.update(columns=[pk.name], **value)

    def __delitem__(self, item):
        del self.model_class[item]

    def insert(self, **data):
        self._migrate_new_columns(data)
        return self.model_class.insert(**data).execute()

    def _apply_where(self, query, filters, conjunction=None):
        conjunction = conjunction or operator.and_
        if filters:
            expressions = [
                (self.model_class._meta.fields[column] == value)
                for column, value in filters.items()]
            query = query.where(reduce(conjunction, expressions))
        return query

    def update(self, columns=None, conjunction=None, **data):
        self._migrate_new_columns(data)
        filters = {}
        if columns:
            for column in columns:
                filters[column] = data.pop(column)

        return self._apply_where(
            self.model_class.update(**data),
            filters,
            conjunction).execute()

    def _query(self, **query):
        self.dataset._resolve_pending(self.name)
        return self._apply_where(self.model_class.select(), query)

    def find(self, **query):
        return self._query(**query).dicts()

    def find_one(self, **query):
        return self.find(**query).get_or_none()

    def all(self):
        return self.find()

    def delete(self, **query):
        return self._apply_where(self.model_class.delete(), query).execute()

    def freeze(self, *args, **kwargs):
        return self.dataset.freeze(self.all(), *args, **kwargs)

    def thaw(self, *args, **kwargs):
        return self.dataset.thaw(self.name, *args, **kwargs)


class Exporter(object):
    def __init__(self, query, iso8601_datetimes=False, base64_bytes=False):
        self.query = query
        self.iso8601_datetimes = iso8601_datetimes
        self.base64_bytes = base64_bytes

    def _export_value(self, value):
        if isinstance(value, _datetime_types):
            return value.isoformat() if self.iso8601_datetimes else str(value)
        elif isinstance(value, (Decimal, uuid.UUID)):
            return str(value)
        elif isinstance(value, bytes):
            if self.base64_bytes:
                return base64.urlsafe_b64encode(value).decode('utf8')
            return value.hex()
        return value

    def export(self, file_obj):
        raise NotImplementedError


_datetime_types = (datetime.datetime, datetime.date, datetime.time)


class JSONExporter(Exporter):
    def _make_default(self):
        def default(o):
            value = self._export_value(o)
            if value is o:
                raise TypeError('Unable to serialize %r as JSON' % o)
            return value
        return default

    def export(self, file_obj, **kwargs):
        json.dump(
            list(self.query),
            file_obj,
            default=self._make_default(),
            **kwargs)


class CSVExporter(Exporter):
    def export(self, file_obj, header=True, **kwargs):
        writer = csv.writer(file_obj, **kwargs)
        tuples = self.query.tuples().execute()
        tuples.initialize()
        if header and getattr(tuples, 'columns', None):
            writer.writerow(tuples.columns)
        for row in tuples:
            writer.writerow([self._export_value(value) for value in row])


class TSVExporter(CSVExporter):
    def export(self, file_obj, header=True, **kwargs):
        kwargs.setdefault('delimiter', '\t')
        return super(TSVExporter, self).export(file_obj, header, **kwargs)


class Importer(object):
    format = None
    atomic = False

    def __init__(self, table, strict=False, iso8601_datetimes=False,
                 base64_bytes=False):
        self.table = table
        self.strict = strict
        self.iso8601_datetimes = iso8601_datetimes
        self.base64_bytes = base64_bytes

        model = self.table.model_class
        self.columns = dict(model._meta.columns)
        self.columns.update(model._meta.fields)

    def _annotate(self, exc, row_number, line_number=None, column=None,
                  value=None):
        return _locate_error(
            exc, self.table.name, self.format, row_number, line_number,
            column, value)

    def _import_value(self, field, value):
        if value is None:
            return value
        if isinstance(field, DateTimeField) and self.iso8601_datetimes:
            value = datetime.datetime.fromisoformat(value)
        elif isinstance(field, DateField) and self.iso8601_datetimes:
            value = datetime.date.fromisoformat(value)
        elif isinstance(field, BlobField):
            if self.base64_bytes:
                value = base64.urlsafe_b64decode(value.encode('utf8'))
            else:
                value = bytes.fromhex(value)
        converted = field.python_value(value)

        # IntegerField/FloatField.python_value() deliberately falls back to
        # the original string on conversion failure. Atomic imports treat
        # that as a failed row, not a value to store in a numeric column.
        if (self.atomic and isinstance(converted, str) and
                isinstance(value, str) and
                isinstance(field, (IntegerField, FloatField))):
            raise DataImportError(
                'Invalid %s value %r.' % (type(field).__name__, value),
                value=value)
        return converted

    def load(self, file_obj):
        raise NotImplementedError


class JSONImporter(Importer):
    format = 'json'

    def load(self, file_obj, **kwargs):
        data = json.load(file_obj, **kwargs)
        count = 0

        for row_number, row in enumerate(data, 1):
            obj = {}
            for key in row:
                field = self.columns.get(key)
                if field is None:
                    if not self.strict:
                        obj[key] = row[key]
                    continue
                try:
                    obj[key] = self._import_value(field, row[key])
                except Exception as exc:
                    raise self._annotate(exc, row_number, column=key,
                                         value=row[key])

            if obj:
                try:
                    self.table.insert(**obj)
                except Exception as exc:
                    raise self._annotate(exc, row_number)
                count += 1

        return count


class CSVImporter(Importer):
    format = 'csv'

    def load(self, file_obj, header=True, **kwargs):
        count = 0
        reader = csv.reader(file_obj, **kwargs)

        header_fields = []
        if header:
            for header_keys in reader:
                if header_keys:
                    break
            else:
                return count

            for idx, key in enumerate(header_keys):
                if key in self.columns or not self.strict:
                    header_fields.append((idx, key, self.columns.get(key)))
        else:
            fields = self.table.model_class._meta.sorted_fields
            for idx, field in enumerate(fields):
                header_fields.append((idx, field.name, field))

        if not header_fields:
            return count

        row_number = 0
        for row in reader:
            if not row:
                continue
            row_number += 1
            line_number = reader.line_num
            obj = {}
            for idx, name, field in header_fields:
                if idx >= len(row):
                    # Preserve the original headerless/short-row IndexError.
                    raise IndexError(
                        'list index out of range for CSV row %d (line %d), '
                        'column %r.' % (row_number, line_number, name))
                value = row[idx]
                if field is None:
                    obj[name] = value
                    continue

                # CSV has no null, treat empty as NULL for non-text fields.
                if value == '' and not isinstance(field, _StringField):
                    value = None
                elif isinstance(field, BooleanField):
                    value = value.lower() in ('1', 't', 'true', 'y', 'yes')
                try:
                    obj[field.name] = self._import_value(field, value)
                except Exception as exc:
                    raise self._annotate(
                        exc, row_number, line_number, field.name, row[idx])

            try:
                self.table.insert(**obj)
            except Exception as exc:
                raise self._annotate(exc, row_number, line_number)
            count += 1

        return count


class TSVImporter(CSVImporter):
    format = 'tsv'

    def load(self, file_obj, header=True, **kwargs):
        kwargs.setdefault('delimiter', '\t')
        return super(TSVImporter, self).load(file_obj, header, **kwargs)
