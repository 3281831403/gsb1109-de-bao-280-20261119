from __future__ import annotations

import sys
from collections.abc import Sequence
from copy import copy, deepcopy
from functools import reduce
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from pypika.enums import Dialects, JoinType, ReferenceOption, SetOperation
from pypika.terms import (
    ArithmeticExpression,
    Criterion,
    EmptyCriterion,
    Field,
    Function,
    Index,
    Node,
    NullValue,
    PeriodCriterion,
    Rollup,
    Star,
    Term,
    Tuple,
    ValueWrapper,
    _StarWithExclusions,
)
from pypika.utils import (
    AmbiguousSourceOutput,
    InsertSelectException,
    JoinException,
    MissingRequiredColumn,
    QueryException,
    RollupException,
    SetOperationException,
    builder,
    format_alias_sql,
    format_quotes,
    ignore_copy,
)

if TYPE_CHECKING:
    if sys.version_info >= (3, 11):
        from typing import Self
    else:
        from typing_extensions import Self

__author__ = "Timothy Heys"
__email__ = "theys@kayak.com"


QB = TypeVar("QB", bound="QueryBuilder")


class Selectable(Node):
    def __init__(self, alias: str) -> None:
        self.alias = alias

    @builder
    def as_(self, alias: str) -> None:
        self.alias = alias

    def field(self, name: str) -> Field:
        return Field(name, table=self)

    @property
    def star(self) -> Star:
        return Star(self)

    @ignore_copy
    def __getattr__(self, name: str) -> Field:
        if name == "__isabstractmethod__":
            # ABCMeta probes class attributes for this marker.
            raise AttributeError("'%s' object has no attribute '%s'" % (self.__class__.__name__, name))
        return self.field(name)

    @ignore_copy
    def __getitem__(self, name: str) -> Field:
        return self.field(name)

    def get_table_name(self) -> str:
        return self.alias


class AliasedQuery(Selectable):
    def __init__(self, name: str, query: Selectable | None = None) -> None:
        super().__init__(alias=name)
        self.name = name
        self.query = query

    def get_sql(self, **kwargs: Any) -> str:
        if self.query is None:
            return self.name
        return self.query.get_sql(**kwargs)

    def __eq__(self, other: AliasedQuery) -> bool:
        return isinstance(other, AliasedQuery) and self.name == other.name

    def __hash__(self) -> int:
        return hash(str(self.name))


class Schema:
    def __init__(self, name: str, parent: Schema | None = None) -> None:
        self._name = name
        self._parent = parent

    def __eq__(self, other: Schema) -> bool:
        return isinstance(other, Schema) and self._name == other._name and self._parent == other._parent

    def __ne__(self, other: Schema) -> bool:
        return not self.__eq__(other)

    @ignore_copy
    def __getattr__(self, item: str) -> Table:
        if item == "__isabstractmethod__":
            raise AttributeError("'%s' object has no attribute '%s'" % (self.__class__.__name__, item))
        return Table(item, schema=self)

    def get_sql(self, quote_char: str | None = None, **kwargs: Any) -> str:
        schema_sql = format_quotes(self._name, quote_char)

        if self._parent is not None:
            return "{parent}.{schema}".format(
                parent=self._parent.get_sql(quote_char=quote_char, **kwargs),
                schema=schema_sql,
            )

        return schema_sql


class Database(Schema):
    @ignore_copy
    def __getattr__(self, item: str) -> Schema:
        if item == "__isabstractmethod__":
            raise AttributeError("'%s' object has no attribute '%s'" % (self.__class__.__name__, item))
        return Schema(item, parent=self)


class Table(Selectable):
    @staticmethod
    def _init_schema(schema: str | list | tuple | Schema | None) -> str | list | tuple | Schema | None:
        # This is a bit complicated in order to support backwards compatibility. It should probably be cleaned up for
        # the next major release. Schema is accepted as a string, list/tuple, Schema instance, or None
        if isinstance(schema, Schema):
            return schema
        if isinstance(schema, (list, tuple)):
            return reduce(lambda obj, s: Schema(s, parent=obj), schema[1:], Schema(schema[0]))
        if schema is not None:
            return Schema(schema)
        return None

    def __init__(
        self,
        name: str,
        schema: Schema | str | None = None,
        alias: str | None = None,
        query_cls: type[Query] | None = None,
    ) -> None:
        super().__init__(alias)
        self._table_name = name
        self._schema = self._init_schema(schema)
        self._query_cls = query_cls or Query
        self._for = None
        self._for_portion = None
        if not issubclass(self._query_cls, Query):
            raise TypeError("Expected 'query_cls' to be subclass of Query")

    def get_table_name(self) -> str:
        return self.alias or self._table_name

    def get_sql(self, **kwargs: Any) -> str:
        quote_char = kwargs.get("quote_char")
        table_sql = format_quotes(self._table_name, quote_char)

        if self._schema is not None:
            table_sql = "{schema}.{table}".format(schema=self._schema.get_sql(**kwargs), table=table_sql)

        if self._for:
            table_sql = "{table} FOR {criterion}".format(table=table_sql, criterion=self._for.get_sql(**kwargs))
        elif self._for_portion:
            table_sql = "{table} FOR PORTION OF {criterion}".format(
                table=table_sql, criterion=self._for_portion.get_sql(**kwargs)
            )

        return format_alias_sql(table_sql, self.alias, **kwargs)

    @builder
    def for_(self, temporal_criterion: Criterion) -> None:
        if self._for:
            raise AttributeError("'Query' object already has attribute for_")
        if self._for_portion:
            raise AttributeError("'Query' object already has attribute for_portion")
        self._for = temporal_criterion

    @builder
    def for_portion(self, period_criterion: PeriodCriterion) -> None:
        if self._for_portion:
            raise AttributeError("'Query' object already has attribute for_portion")
        if self._for:
            raise AttributeError("'Query' object already has attribute for_")
        self._for_portion = period_criterion

    def __str__(self) -> str:
        return self.get_sql(quote_char='"')

    def __eq__(self, other) -> bool:
        if not isinstance(other, Table):
            return False

        if self._table_name != other._table_name:
            return False

        if self._schema != other._schema:
            return False

        if self.alias != other.alias:
            return False

        return True

    def __repr__(self) -> str:
        if self._schema:
            return "Table('{}', schema='{}')".format(self._table_name, self._schema)
        return "Table('{}')".format(self._table_name)

    def __ne__(self, other: Any) -> bool:
        return not self.__eq__(other)

    def __hash__(self) -> int:
        return hash(str(self))

    def select(self, *terms: int | float | str | bool | Term | Field) -> QueryBuilder:
        """
        Perform a SELECT operation on the current table

        :param terms:
            Type:  list[expression]

            A list of terms to select. These can be any type of int, float, str, bool or Term or a Field.

        :return:  QueryBuilder
        """
        return self._query_cls.from_(self).select(*terms)

    def update(self) -> QueryBuilder:
        """
        Perform an UPDATE operation on the current table

        :return: QueryBuilder
        """
        return self._query_cls.update(self)

    def insert(self, *terms: int | float | str | bool | Term | Field) -> QueryBuilder:
        """
        Perform an INSERT operation on the current table

        :param terms:
            Type: list[expression]

            A list of terms to select. These can be any type of int, float, str, bool or  any other valid data

        :return: QueryBuilder
        """
        return self._query_cls.into(self).insert(*terms)


T = TypeVar("T", bound=Table)


def table_class(
    name: str,
    schema: Schema | str | None = None,
    alias: str | None = None,
    query_cls: type[Query] | None = None,
):
    """
    A decorator for creating a new table via class-style syntax.

    >>> @table_class("user")
    ... class User(Table):
    ...     id = Field("_id")
    ...     name = Field("name", alias="username")
    """

    def builder(cls: type[T]) -> T:
        if not issubclass(cls, Table):
            raise TypeError(f"{cls.__name__} must be a subclass of Table.")
        table = cls(name=name, schema=schema, alias=alias, query_cls=query_cls)
        for field in cls.__dict__.values():
            if isinstance(field, Field):
                field.table = table
        return table

    return builder


def make_tables(*names: tuple[str, str] | str, **kwargs: Any) -> list[Table]:
    """
    Shortcut to create many tables. If `names` param is a tuple, the first
    position will refer to the `_table_name` while the second will be its `alias`.
    Any other data structure will be treated as a whole as the `_table_name`.
    """
    tables = []
    for name in names:
        if isinstance(name, tuple) and len(name) == 2:
            t = Table(
                name=name[0],
                alias=name[1],
                schema=kwargs.get("schema"),
                query_cls=kwargs.get("query_cls"),
            )
        else:
            t = Table(
                name=name,
                schema=kwargs.get("schema"),
                query_cls=kwargs.get("query_cls"),
            )
        tables.append(t)
    return tables


class Column:
    """Represents a column."""

    def __init__(
        self,
        column_name: str,
        column_type: str | None = None,
        nullable: bool | None = None,
        default: Any | Term | None = None,
    ) -> None:
        self.name = column_name
        self.type = column_type
        self.nullable = nullable
        self.default = default if default is None or isinstance(default, Term) else ValueWrapper(default)

    def get_name_sql(self, **kwargs: Any) -> str:
        quote_char = kwargs.get("quote_char")

        column_sql = "{name}".format(
            name=format_quotes(self.name, quote_char),
        )

        return column_sql

    def get_sql(self, **kwargs: Any) -> str:
        column_sql = "{name}{type}{nullable}{default}".format(
            name=self.get_name_sql(**kwargs),
            type=" {}".format(self.type) if self.type else "",
            nullable=" {}".format("NULL" if self.nullable else "NOT NULL") if self.nullable is not None else "",
            default=" {}".format("DEFAULT " + self.default.get_sql(**kwargs)) if self.default else "",
        )

        return column_sql

    def __str__(self) -> str:
        return self.get_sql(quote_char='"')


def make_columns(*names: tuple[str, str] | str) -> list[Column]:
    """
    Shortcut to create many columns. If `names` param is a tuple, the first
    position will refer to the `name` while the second will be its `type`.
    Any other data structure will be treated as a whole as the `name`.
    """
    columns = []
    for name in names:
        if isinstance(name, tuple) and len(name) == 2:
            column = Column(column_name=name[0], column_type=name[1])
        else:
            column = Column(column_name=name)
        columns.append(column)

    return columns


class PeriodFor:
    def __init__(self, name: str, start_column: str | Column, end_column: str | Column) -> None:
        self.name = name
        self.start_column = start_column if isinstance(start_column, Column) else Column(start_column)
        self.end_column = end_column if isinstance(end_column, Column) else Column(end_column)

    def get_sql(self, **kwargs: Any) -> str:
        quote_char = kwargs.get("quote_char")

        period_for_sql = "PERIOD FOR {name} ({start_column_name},{end_column_name})".format(
            name=format_quotes(self.name, quote_char),
            start_column_name=self.start_column.get_name_sql(**kwargs),
            end_column_name=self.end_column.get_name_sql(**kwargs),
        )

        return period_for_sql


# for typing in Query's methods
_TableClass = Table


class Query:
    """
    Query is the primary class and entry point in pypika. It is used to build queries iteratively using the builder
    design
    pattern.

    This class is immutable.

    Examples
    --------
    Simple query

    .. code-block:: python

        from pypika import Query, Field
        q = Query.from_('customers').select('*').where(Field("id") == 1)
    """

    @classmethod
    def _builder(cls, **kwargs: Any) -> QueryBuilder:
        return QueryBuilder(**kwargs)

    @classmethod
    def from_(cls, table: Selectable | str, **kwargs: Any) -> QueryBuilder:
        """
        Query builder entry point.  Initializes query building and sets the table to select from.  When using this
        function, the query becomes a SELECT query.

        :param table:
            Type: Table or str

            An instance of a Table object or a string table name.

        :return: QueryBuilder
        """
        return cls._builder(**kwargs).from_(table)

    @classmethod
    def create_table(cls, table: str | Table) -> CreateQueryBuilder:
        """
        Query builder entry point. Initializes query building and sets the table name to be created. When using this
        function, the query becomes a CREATE statement.

        :param table: An instance of a Table object or a string table name.

        :return: CreateQueryBuilder
        """
        return CreateQueryBuilder().create_table(table)

    @classmethod
    def create_index(cls, index: str | Index) -> CreateIndexBuilder:
        """
        Query builder entry point. Initializes query building and sets the index name to be created. When using this
        function, the query becomes a CREATE statement.
        """
        return CreateIndexBuilder().create_index(index)

    @classmethod
    def drop_database(cls, database: Database | Table) -> DropQueryBuilder:
        """
        Query builder entry point. Initializes query building and sets the table name to be dropped. When using this
        function, the query becomes a DROP statement.

        :param database: An instance of a Database object or a string database name.

        :return: DropQueryBuilder
        """
        return DropQueryBuilder().drop_database(database)

    @classmethod
    def drop_table(cls, table: str | Table) -> DropQueryBuilder:
        """
        Query builder entry point. Initializes query building and sets the table name to be dropped. When using this
        function, the query becomes a DROP statement.

        :param table: An instance of a Table object or a string table name.

        :return: DropQueryBuilder
        """
        return DropQueryBuilder().drop_table(table)

    @classmethod
    def drop_user(cls, user: str) -> DropQueryBuilder:
        """
        Query builder entry point. Initializes query building and sets the table name to be dropped. When using this
        function, the query becomes a DROP statement.

        :param user: String user name.

        :return: DropQueryBuilder
        """
        return DropQueryBuilder().drop_user(user)

    @classmethod
    def drop_view(cls, view: str) -> DropQueryBuilder:
        """
        Query builder entry point. Initializes query building and sets the table name to be dropped. When using this
        function, the query becomes a DROP statement.

        :param view: String view name.

        :return: DropQueryBuilder
        """
        return DropQueryBuilder().drop_view(view)

    @classmethod
    def drop_index(cls, index: str | Index) -> DropQueryBuilder:
        """
        Query builder entry point. Initializes query building and sets the index name to be dropped. When using this
        function, the query becomes a DROP statement.
        """
        return DropQueryBuilder().drop_index(index)

    @classmethod
    def into(cls, table: Table | str, **kwargs: Any) -> QueryBuilder:
        """
        Query builder entry point.  Initializes query building and sets the table to insert into.  When using this
        function, the query becomes an INSERT query.

        :param table:
            Type: Table or str

            An instance of a Table object or a string table name.

        :return QueryBuilder
        """
        return cls._builder(**kwargs).into(table)

    @classmethod
    def with_(cls, table: str | Selectable, name: str, **kwargs: Any) -> QueryBuilder:
        return cls._builder(**kwargs).with_(table, name)

    @classmethod
    def select(cls, *terms: int | float | str | bool | Term, **kwargs: Any) -> QueryBuilder:
        """
        Query builder entry point.  Initializes query building without a table and selects fields.  Useful when testing
        SQL functions.

        :param terms:
            Type: list[expression]

            A list of terms to select.  These can be any type of int, float, str, bool, or Term.  They cannot be a Field
            unless the function ``Query.from_`` is called first.

        :return: QueryBuilder
        """
        return cls._builder(**kwargs).select(*terms)

    @classmethod
    def update(cls, table: str | Table, **kwargs) -> QueryBuilder:
        """
        Query builder entry point.  Initializes query building and sets the table to update.  When using this
        function, the query becomes an UPDATE query.

        :param table:
            Type: Table or str

            An instance of a Table object or a string table name.

        :return: QueryBuilder
        """
        return cls._builder(**kwargs).update(table)

    @classmethod
    def Table(cls, table_name: str, **kwargs) -> _TableClass:
        """
        Convenience method for creating a Table that uses this Query class.

        :param table_name:
            Type: str

            A string table name.

        :return: Table
        """
        kwargs["query_cls"] = cls
        return Table(table_name, **kwargs)

    @classmethod
    def Tables(cls, *names: tuple[str, str] | str, **kwargs: Any) -> list[_TableClass]:
        """
        Convenience method for creating many tables that uses this Query class.
        See ``Query.make_tables`` for details.

        :param names:
            Type: list[str or tuple]

            A list of string table names, or name and alias tuples.

        :return: Table
        """
        kwargs["query_cls"] = cls
        return make_tables(*names, **kwargs)


class _SetOperation(Selectable, Term):
    """
    A Query class wrapper for a all set operations, Union DISTINCT or ALL, Intersect, Except or Minus

    Created via the functions `Query.union`,`Query.union_all`,`Query.intersect`, `Query.except_of`,`Query.minus`.

    This class should not be instantiated directly.
    """

    def __init__(
        self,
        base_query: QueryBuilder,
        set_operation_query: QueryBuilder | _SetOperation,
        set_operation: SetOperation,
        alias: str | None = None,
        wrapper_cls: type[ValueWrapper] = ValueWrapper,
    ):
        super().__init__(alias)
        self.base_query = base_query
        self._set_operation = [(set_operation, set_operation_query)]
        self._orderbys = []

        self._limit = None
        self._offset = None

        self._wrapper_cls = wrapper_cls

    @builder
    def orderby(self, *fields: Field, **kwargs: Any) -> None:
        for field in fields:
            field = (
                Field(field, table=self.base_query._from[0])
                if isinstance(field, str)
                else self.base_query.wrap_constant(field)
            )

            self._orderbys.append((field, kwargs.get("order")))

    @builder
    def limit(self, limit: int) -> None:
        self._limit = limit

    @builder
    def offset(self, offset: int) -> None:
        self._offset = offset

    @builder
    def union(self, other: Selectable) -> None:
        self._set_operation.append((SetOperation.union, other))

    @builder
    def union_all(self, other: Selectable) -> None:
        self._set_operation.append((SetOperation.union_all, other))

    @builder
    def intersect(self, other: Selectable) -> None:
        self._set_operation.append((SetOperation.intersect, other))

    @builder
    def except_of(self, other: Selectable) -> None:
        self._set_operation.append((SetOperation.except_of, other))

    @builder
    def minus(self, other: Selectable) -> None:
        self._set_operation.append((SetOperation.minus, other))

    def __add__(self, other: Selectable) -> _SetOperation:
        return self.union(other)

    def __mul__(self, other: Selectable) -> _SetOperation:
        return self.union_all(other)

    def __sub__(self, other: QueryBuilder | _SetOperation) -> _SetOperation:
        return self.minus(other)

    def __str__(self) -> str:
        return self.get_sql()

    def get_sql(self, with_alias: bool = False, subquery: bool = False, **kwargs: Any) -> str:
        set_operation_template = " {type} {query_string}"

        kwargs.setdefault("dialect", self.base_query.dialect)
        # This initializes the quote char based on the base query, which could be a dialect specific query class
        # This might be overridden if quote_char is set explicitly in kwargs
        kwargs.setdefault("quote_char", self.base_query.QUOTE_CHAR)

        base_querystring = self.base_query.get_sql(subquery=self.base_query.wrap_set_operation_queries, **kwargs)

        querystring = base_querystring
        for set_operation, set_operation_query in self._set_operation:
            # A nested set operation is always parenthesised so that it keeps its grouping
            set_operation_querystring = set_operation_query.get_sql(
                subquery=isinstance(set_operation_query, _SetOperation) or self.base_query.wrap_set_operation_queries,
                **kwargs,
            )

            set_operation_selects = (
                set_operation_query.base_query._selects
                if isinstance(set_operation_query, _SetOperation)
                else set_operation_query._selects
            )
            if len(self.base_query._selects) != len(set_operation_selects):
                raise SetOperationException(
                    "Queries must have an equal number of select statements in a set operation."
                    "\n\nMain Query:\n{query1}\n\nSet Operations Query:\n{query2}".format(
                        query1=base_querystring, query2=set_operation_querystring
                    )
                )

            querystring += set_operation_template.format(
                type=set_operation.value, query_string=set_operation_querystring
            )

        if self._orderbys:
            querystring += self._orderby_sql(**kwargs)

        if self._limit is not None:
            querystring += self._limit_sql()

        if self._offset:
            querystring += self._offset_sql()

        if subquery:
            querystring = "({query})".format(query=querystring, **kwargs)

        if with_alias:
            return format_alias_sql(querystring, self.alias or self._table_name, **kwargs)

        return querystring

    def _orderby_sql(self, quote_char: str | None = None, **kwargs: Any) -> str:
        """
        Produces the ORDER BY part of the query.  This is a list of fields and possibly their directionality, ASC or
        DESC. The clauses are stored in the query under self._orderbys as a list of tuples containing the field and
        directionality (which can be None).

        If an order by field is used in the select clause, determined by a matching , then the ORDER BY clause will use
        the alias, otherwise the field will be rendered as SQL.
        """
        clauses = []
        selected_aliases = {s.alias for s in self.base_query._selects}
        for field, directionality in self._orderbys:
            term = (
                format_quotes(field.alias, quote_char)
                if field.alias and field.alias in selected_aliases
                else field.get_sql(quote_char=quote_char, **kwargs)
            )

            clauses.append(
                "{term} {orient}".format(term=term, orient=directionality.value) if directionality is not None else term
            )

        return " ORDER BY {orderby}".format(orderby=",".join(clauses))

    def _offset_sql(self) -> str:
        return " OFFSET {offset}".format(offset=self._offset)

    def _limit_sql(self) -> str:
        return " LIMIT {limit}".format(limit=self._limit)


class SourceOutput:
    """Selects an output exposed by the source query of an ``INSERT ... SELECT``.

    An output can be selected in three ways:

    * by exposed name, e.g. ``SourceOutput("id")``. When the source exposes more
      than one output with that name an :class:`~pypika.utils.AmbiguousSourceOutput`
      is raised unless ``occurrence`` disambiguates it.
    * by name and zero-based occurrence, e.g. ``SourceOutput("id", occurrence=1)``.
    * by zero-based position in the source projection, e.g. ``SourceOutput(position=0)``.

    ``occurrence`` and ``position`` are deliberately distinct: the occurrence is
    an index within the outputs sharing a name, while the position is the index
    in the whole rendered projection. Use the position when the projection is
    reordered but the same logical output should be selected.
    """

    def __init__(
        self,
        name: str | None = None,
        occurrence: int | None = None,
        position: int | None = None,
    ) -> None:
        if name is None and position is None:
            raise TypeError("A source output requires a name, a position, or both")
        if occurrence is not None and name is None:
            raise TypeError("A source output occurrence requires a name")
        self.name = name
        self.occurrence = occurrence
        self.position = position

        # Populated when the selector is resolved against a source query.
        self.term: Term | None = None
        self.resolved_position: int | None = None

    @classmethod
    def at(cls, position: int) -> SourceOutput:
        """Select the output at a zero-based position in the source projection."""
        return cls(position=position)

    @classmethod
    def output(cls, name: str, occurrence: int | None = None) -> SourceOutput:
        return cls(name=name, occurrence=occurrence)

    @classmethod
    def first(cls, name: str) -> SourceOutput:
        return cls(name=name, occurrence=0)

    @classmethod
    def second(cls, name: str) -> SourceOutput:
        return cls(name=name, occurrence=1)

    def __repr__(self) -> str:
        parts = []
        if self.name is not None:
            parts.append("name={!r}".format(self.name))
        if self.occurrence is not None:
            parts.append("occurrence={!r}".format(self.occurrence))
        if self.position is not None:
            parts.append("position={!r}".format(self.position))
        return "SourceOutput({})".format(", ".join(parts))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SourceOutput):
            return NotImplemented
        return (self.name, self.occurrence, self.position) == (other.name, other.occurrence, other.position)

    def __hash__(self) -> int:
        return hash((self.name, self.occurrence, self.position))


def source_output(
    name: str | None = None,
    occurrence: int | None = None,
    position: int | None = None,
) -> SourceOutput:
    """Convenience factory for :class:`SourceOutput`."""
    return SourceOutput(name=name, occurrence=occurrence, position=position)


class SourceColumns:
    """The outputs which a source query exposes to an ``INSERT`` clause.

    Resolution is structural: only the SELECT projection which the source query
    actually exposes is considered. For a set operation this is the projection
    of its base (left-hand) query. Fields in other branches therefore cannot
    masquerade as additional top-level output names.
    """

    def __init__(self, outputs: Sequence[SourceOutput]) -> None:
        self.outputs = list(outputs)

    @property
    def names(self) -> list[str | None]:
        return [output.name for output in self.outputs]

    @property
    def positions(self) -> list[int]:
        return [output.resolved_position for output in self.outputs]

    def _describe(self, output: SourceOutput) -> str:
        name = output.name if output.name is not None else "<expression>"
        return "position {position} ({name})".format(position=output.resolved_position + 1, name=name)

    def resolve(self, selector: str | int | SourceOutput) -> SourceOutput:
        """Resolve a selector to exactly one source output."""
        if isinstance(selector, SourceOutput):
            return self._resolve_output(selector)
        if isinstance(selector, bool):
            raise TypeError("A source output cannot be selected with a bool")
        if isinstance(selector, int):
            return self._at(selector)
        if isinstance(selector, str):
            return self._resolve_output(SourceOutput(name=selector))
        raise TypeError("A source output must be selected by name, position, or SourceOutput")

    def _at(self, position: int) -> SourceOutput:
        if position < 0 or position >= len(self.outputs):
            raise InsertSelectException(
                "Source output position {position} is out of range; the source exposes {count} output(s)".format(
                    position=position + 1, count=len(self.outputs)
                )
            )
        return self.outputs[position]

    def _resolve_output(self, selector: SourceOutput) -> SourceOutput:
        if selector.position is not None:
            by_position = self._at(selector.position)
            if selector.name is not None and by_position.name != selector.name:
                raise InsertSelectException(
                    "Source output position {position} is {actual!r}, not {expected!r}".format(
                        position=selector.position + 1,
                        actual=by_position.name,
                        expected=selector.name,
                    )
                )
            return by_position

        name = selector.name
        matches = [output for output in self.outputs if output.name == name]
        if not matches:
            raise InsertSelectException(
                "Source output {name!r} is not exposed by the source query; available outputs are [{available}]".format(
                    name=name,
                    available=", ".join(self._describe(output) for output in self.outputs),
                )
            )

        if selector.occurrence is not None:
            occurrence = selector.occurrence
            if occurrence < 0:
                occurrence += len(matches)
            if occurrence < 0 or occurrence >= len(matches):
                raise InsertSelectException(
                    "Source output {name!r} has {count} occurrence(s); occurrence {requested} is out of range".format(
                        name=name, count=len(matches), requested=selector.occurrence
                    )
                )
            return matches[occurrence]

        if len(matches) > 1:
            raise AmbiguousSourceOutput(
                "Source output {name!r} is ambiguous; it matches {matches}".format(
                    name=name,
                    matches=", ".join(self._describe(output) for output in matches),
                )
            )
        return matches[0]

    def __iter__(self):
        return iter(self.outputs)

    def __len__(self) -> int:
        return len(self.outputs)

    def __repr__(self) -> str:
        return "SourceColumns({outputs!r})".format(outputs=self.outputs)


def _source_output_name(term: Term) -> str | None:
    from pypika.terms import Star, _StarWithExclusions

    if isinstance(term, (Star, _StarWithExclusions)):
        return None
    if getattr(term, "alias", None) is not None:
        return term.alias
    if isinstance(term, Field):
        return term.name
    return None


def _make_source_outputs(terms: Sequence[Term]) -> SourceColumns:
    outputs = []
    for position, term in enumerate(terms):
        output = SourceOutput(name=_source_output_name(term), position=position)
        output.term = term
        output.resolved_position = position
        outputs.append(output)
    return SourceColumns(outputs)


def _source_outputs(query: Any) -> SourceColumns:
    """Return the outputs a source query actually exposes to an INSERT."""
    if isinstance(query, _SetOperation):
        return _source_outputs(query.base_query)
    if isinstance(query, QueryBuilder):
        return _make_source_outputs(query._selects)
    if isinstance(query, Table):
        # A bare table exposes its columns, but their names are not known until
        # the database is queried. A mapping against a bare table can still use
        # explicit source names, which are rendered as table-qualified fields.
        return SourceColumns([])
    raise TypeError(
        "An INSERT SELECT mapping requires a QueryBuilder, set operation, or Table source, got {}".format(
            type(query).__name__
        )
    )


class _ExplicitNull:
    """Marker for a target column which must be written as an explicit SQL NULL."""

    def __repr__(self) -> str:
        return "NULL"


INSERT_NULL = _ExplicitNull()


class InsertColumn:
    """Declares the source for one target column of an ``INSERT ... SELECT``.

    :param column:
        The target column name (or a ``Field`` belonging to the target table).
    :param source:
        The source output: a name, a zero-based position, a :class:`SourceOutput`,
        or :data:`INSERT_NULL` to write an explicit ``NULL``. When omitted the
        target column name is used as the source output name.
    :param occurrence:
        Disambiguates duplicate source output names. ``0`` is the first output
        named ``source``, ``1`` the second, and so on.
    :param required:
        When ``True`` the column must be present in the mapping. A mapping which
        omits it raises :class:`~pypika.utils.MissingRequiredColumn` before any
        SQL is written.
    """

    def __init__(
        self,
        column: str | Field,
        source: str | int | SourceOutput | _ExplicitNull | None = None,
        occurrence: int | None = None,
        required: bool = False,
    ) -> None:
        self.column = column
        self.required = required

        if occurrence is not None:
            if source is None and not isinstance(column, Field):
                source = column
            if isinstance(source, str):
                source = SourceOutput(source, occurrence=occurrence)
            elif source is None and isinstance(column, Field):
                source = SourceOutput(column.name, occurrence=occurrence)
        elif source is None:
            source = column.name if isinstance(column, Field) else column
        self.source = source

    @classmethod
    def null(cls, column: str | Field, required: bool = False) -> InsertColumn:
        """Declare a target column which is written as an explicit SQL ``NULL``."""
        return cls(column, source=INSERT_NULL, required=required)

    @classmethod
    def at(cls, column: str | Field, position: int, required: bool = False) -> InsertColumn:
        """Declare a target column sourced from a zero-based projection position."""
        return cls(column, source=SourceOutput(position=position), required=required)

    @classmethod
    def output(
        cls,
        column: str | Field,
        name: str,
        occurrence: int | None = None,
        required: bool = False,
    ) -> InsertColumn:
        """Declare a target column sourced from a named source output."""
        return cls(column, source=SourceOutput(name=name, occurrence=occurrence), required=required)

    def null_value(self) -> InsertColumn:
        copy_ = copy(self)
        copy_.source = INSERT_NULL
        return copy_

    def from_output(
        self,
        name: str | None = None,
        occurrence: int | None = None,
        position: int | None = None,
        required: bool | None = None,
    ) -> InsertColumn:
        copy_ = copy(self)
        copy_.source = SourceOutput(name=name, occurrence=occurrence, position=position)
        if required is not None:
            copy_.required = required
        return copy_

    def as_required(self, required: bool = True) -> InsertColumn:
        copy_ = copy(self)
        copy_.required = required
        return copy_

    @property
    def column_name(self) -> str:
        return self.column.name if isinstance(self.column, Field) else str(self.column)

    @property
    def is_required(self) -> bool:
        return self.required

    @property
    def is_null(self) -> bool:
        return self.source is INSERT_NULL

    def __repr__(self) -> str:
        return "InsertColumn({column!r}, source={source!r}, required={required!r})".format(
            column=self.column_name, source=self.source, required=self.required
        )


def _normalize_insert_column(mapping: Any) -> InsertColumn:
    if isinstance(mapping, InsertColumn):
        return mapping
    if isinstance(mapping, dict):
        allowed = {"column", "target", "source", "from_", "output", "occurrence", "position", "required", "null"}
        unknown = set(mapping) - allowed
        if unknown:
            raise TypeError("Unknown insert mapping keys: {}".format(", ".join(sorted(map(str, unknown)))))
        column = mapping.get("column", mapping.get("target"))
        if column is None:
            raise TypeError("An insert mapping requires a 'column' or 'target' key")
        if mapping.get("null"):
            return InsertColumn.null(column, required=mapping.get("required", False))
        source = mapping.get("source", mapping.get("from_", mapping.get("output")))
        if source is None and mapping.get("position") is not None:
            source = SourceOutput(position=mapping["position"])
        return InsertColumn(
            column,
            source=source,
            occurrence=mapping.get("occurrence"),
            required=mapping.get("required", False),
        )
    if isinstance(mapping, (tuple, list)) and len(mapping) == 2:
        return InsertColumn(mapping[0], source=mapping[1])
    return InsertColumn(mapping)


def _is_target_map(value: Any) -> bool:
    """True for a single mapping dict such as ``{"biz_no": "receipt_id"}``."""
    if not isinstance(value, dict) or not value:
        return False
    if set(value) & {"column", "target", "source", "from_", "output", "occurrence", "position", "required", "null"}:
        return False
    return all(
        selector is None or isinstance(selector, (str, int, SourceOutput, _ExplicitNull))
        for selector in value.values()
    )


class InsertSelectMapping:
    """Declarative target-to-source mapping for an ``INSERT ... SELECT``.

    Entries are declared in target/output order. Each entry maps one target
    column to one source output, or writes an explicit ``NULL``. Target columns
    which are not declared are omitted from the INSERT column list, allowing the
    database default to apply (for example to a generated ingestion batch).

    ``required`` declares target columns which must be mapped. Missing entries
    are reported when the query is rendered, before anything is written to the
    database. A column can also be marked required on its own entry via
    ``InsertColumn(..., required=True)``.
    """

    NULL = INSERT_NULL

    def __init__(
        self,
        *mappings: Any,
        required: Sequence[str] | None = None,
        validate: bool = True,
        source: QueryBuilder | _SetOperation | None = None,
    ) -> None:
        self.columns: list[InsertColumn] = []
        self.required_columns: list[str] = list(required or ())
        self.validate = validate
        self.source = source

        if len(mappings) == 1 and _is_target_map(mappings[0]):
            mappings = tuple(
                InsertColumn(column, source=INSERT_NULL if selector is None else selector)
                for column, selector in mappings[0].items()
            )

        for mapping in mappings:
            if isinstance(mapping, InsertSelectMapping):
                self.columns.extend(copy(mapping.columns))
                self.required_columns.extend(mapping.required_columns)
            elif mapping is None:
                continue
            else:
                entry = _normalize_insert_column(mapping)
                self.columns.append(entry)
                if entry.required and entry.column_name not in self.required_columns:
                    self.required_columns.append(entry.column_name)

    @classmethod
    def from_dict(cls, mapping: dict[str, Any], **kwargs: Any) -> InsertSelectMapping:
        return cls(
            *[InsertColumn(column, source=source) for column, source in mapping.items()],
            **kwargs,
        )

    def map(
        self,
        column: str | Field,
        source: str | int | SourceOutput | _ExplicitNull | None = None,
        occurrence: int | None = None,
        required: bool = False,
    ) -> InsertSelectMapping:
        copy_ = copy(self)
        copy_.columns = list(self.columns)
        copy_.required_columns = list(self.required_columns)
        copy_.columns.append(InsertColumn(column, source=source, occurrence=occurrence, required=required))
        if required and copy_.columns[-1].column_name not in copy_.required_columns:
            copy_.required_columns.append(copy_.columns[-1].column_name)
        return copy_

    def null(self, column: str | Field, required: bool = False) -> InsertSelectMapping:
        return self.map(column, source=INSERT_NULL, required=required)

    def require(self, *columns: str) -> InsertSelectMapping:
        copy_ = copy(self)
        copy_.columns = list(self.columns)
        copy_.required_columns = list(self.required_columns)
        for column in columns:
            if column not in copy_.required_columns:
                copy_.required_columns.append(column)
        return copy_

    def with_source(self, source: QueryBuilder | _SetOperation) -> InsertSelectMapping:
        copy_ = copy(self)
        copy_.columns = list(self.columns)
        copy_.required_columns = list(self.required_columns)
        copy_.source = source
        return copy_

    def validate_for(
        self, source: SourceColumns | QueryBuilder | _SetOperation | None = None
    ) -> list[tuple[InsertColumn, SourceOutput | None]]:
        """Resolve and validate the mapping, returning target/output pairs."""
        if isinstance(source, (QueryBuilder, _SetOperation)):
            source = _source_outputs(source)
        if source is None and self.source is not None:
            source = _source_outputs(self.source)

        seen: set[str] = set()
        resolved: list[tuple[InsertColumn, SourceOutput | None]] = []
        for entry in self.columns:
            name = entry.column_name
            if name in seen:
                raise InsertSelectException("Target column {!r} is mapped more than once".format(name))
            seen.add(name)

            if entry.is_null:
                resolved.append((entry, None))
                continue

            if source is None:
                # A bare table source cannot enumerate its outputs; the selector
                # is resolved lazily when the SQL is rendered.
                resolved.append((entry, None))
                continue

            resolved.append((entry, source.resolve(entry.source)))

        missing = [column for column in self.required_columns if column not in seen]
        if missing and self.validate:
            raise MissingRequiredColumn(
                "Required target column(s) not mapped: {}".format(", ".join(missing))
            )
        return resolved

    def __iter__(self):
        return iter(self.columns)

    def __len__(self) -> int:
        return len(self.columns)

    def __repr__(self) -> str:
        return "InsertSelectMapping({columns!r}, required={required!r})".format(
            columns=self.columns, required=self.required_columns
        )


def _unique_source_alias(name: str | None, position: int, used: set[str]) -> str:
    if name is None:
        alias = "__pypika_src_{}".format(position)
    elif name in used:
        alias = "{}_{}".format(name, position)
        while alias in used:
            alias = "_{}{}".format(alias, position)
    else:
        alias = name
    used.add(alias)
    return alias


def _branch_queries(source: QueryBuilder | _SetOperation) -> list[QueryBuilder]:
    if not isinstance(source, _SetOperation):
        return [source]

    branches: list[QueryBuilder] = []

    def collect(branch: Any) -> None:
        if isinstance(branch, _SetOperation):
            collect(branch.base_query)
            for _, other in branch._set_operation:
                collect(other)
        else:
            branches.append(branch)

    collect(source)
    return branches


def _alias_source_outputs(
    source: QueryBuilder | _SetOperation,
    aliases: Sequence[str],
) -> tuple[QueryBuilder | _SetOperation, str]:
    """Give every branch of a merged source stable, unique output aliases.

    The returned query can be used as a derived table whose outputs are known
    by ``aliases``. Aliasing each branch (rather than relying on a derived
    column list) keeps the SQL valid on databases such as SQLite which reject
    ``AS alias (columns)`` for subqueries.
    """
    aliased = deepcopy(source)
    for branch in _branch_queries(aliased):
        for position, term in enumerate(branch._selects):
            if position < len(aliases):
                term.alias = aliases[position]

    alias = getattr(source, "alias", None) or "src"
    if isinstance(aliased, _SetOperation):
        aliased.alias = alias
        _disable_set_operation_wrapping(aliased)

    return aliased, alias


def _disable_set_operation_wrapping(query: _SetOperation) -> None:
    query.base_query.wrap_set_operation_queries = False
    for _, other in query._set_operation:
        if isinstance(other, _SetOperation):
            _disable_set_operation_wrapping(other)
        else:
            other.wrap_set_operation_queries = False


class QueryBuilder(Selectable, Term):
    """
    Query Builder is the main class in pypika which stores the state of a query and offers functions which allow the
    state to be branched immutably.
    """

    QUOTE_CHAR = '"'
    SECONDARY_QUOTE_CHAR = "'"
    ALIAS_QUOTE_CHAR = None
    QUERY_ALIAS_QUOTE_CHAR = None
    QUERY_CLS = Query

    def __init__(
        self,
        dialect: Dialects | None = None,
        wrap_set_operation_queries: bool = True,
        wrapper_cls: type[ValueWrapper] = ValueWrapper,
        immutable: bool = True,
        as_keyword: bool = False,
    ):
        super().__init__(None)

        self._from = []
        self._insert_table = None
        self._update_table = None
        self._delete_from = False
        self._replace = False

        self._with = []
        self._selects = []
        self._force_indexes = []
        self._use_indexes = []
        self._columns = []
        self._values = []
        self._distinct = False
        self._ignore = False

        self._for_update = False

        self._wheres = None
        self._prewheres = None
        self._groupbys = []
        self._with_totals = False
        self._havings = None
        self._qualifys = None
        self._orderbys = []
        self._joins = []
        self._unions = []
        self._using = []

        self._limit = None
        self._offset = None

        self._updates = []

        self._select_star = False
        self._select_star_tables = set()
        self._mysql_rollup = False
        self._select_into = False
        self._insert_select_mapping = None

        self._subquery_count = 0
        self._foreign_table = False

        self.dialect = dialect
        self.as_keyword = as_keyword
        self.wrap_set_operation_queries = wrap_set_operation_queries

        self._wrapper_cls = wrapper_cls

        self.immutable = immutable

    def __copy__(self) -> QueryBuilder:
        newone = type(self).__new__(type(self))
        newone.__dict__.update(self.__dict__)
        newone._select_star_tables = copy(self._select_star_tables)
        newone._from = copy(self._from)
        newone._with = copy(self._with)
        newone._selects = copy(self._selects)
        newone._columns = copy(self._columns)
        newone._values = copy(self._values)
        newone._groupbys = copy(self._groupbys)
        newone._orderbys = copy(self._orderbys)
        newone._joins = copy(self._joins)
        newone._unions = copy(self._unions)
        newone._updates = copy(self._updates)
        newone._force_indexes = copy(self._force_indexes)
        newone._use_indexes = copy(self._use_indexes)
        return newone

    @builder
    def from_(self, selectable: Selectable | Query | str) -> None:
        """
        Adds a table to the query. This function can only be called once and will raise an AttributeError if called a
        second time.

        :param selectable:
            Type: ``Table``, ``Query``, or ``str``

            When a ``str`` is passed, a table with the name matching the ``str`` value is used.

        :returns
            A copy of the query with the table added.
        """

        self._from.append(Table(selectable) if isinstance(selectable, str) else selectable)

        if isinstance(selectable, (QueryBuilder, _SetOperation)) and selectable.alias is None:
            if isinstance(selectable, QueryBuilder):
                sub_query_count = selectable._subquery_count
            else:
                sub_query_count = 0

            sub_query_count = max(self._subquery_count, sub_query_count)
            selectable.alias = "sq%d" % sub_query_count
            self._subquery_count = sub_query_count + 1

    @builder
    def replace_table(self, current_table: Table | None, new_table: Table | None) -> None:
        """
        Replaces all occurrences of the specified table with the new table. Useful when reusing fields across
        queries.

        :param current_table:
            The table instance to be replaces.
        :param new_table:
            The table instance to replace with.
        :return:
            A copy of the query with the tables replaced.
        """
        self._from = [new_table if table == current_table else table for table in self._from]
        self._insert_table = new_table if self._insert_table == current_table else self._insert_table
        self._update_table = new_table if self._update_table == current_table else self._update_table

        self._with = [alias_query.replace_table(current_table, new_table) for alias_query in self._with]
        self._selects = [select.replace_table(current_table, new_table) for select in self._selects]
        self._columns = [column.replace_table(current_table, new_table) for column in self._columns]
        self._values = [
            [value.replace_table(current_table, new_table) for value in value_list] for value_list in self._values
        ]

        self._wheres = self._wheres.replace_table(current_table, new_table) if self._wheres else None
        self._prewheres = self._prewheres.replace_table(current_table, new_table) if self._prewheres else None
        self._groupbys = [groupby.replace_table(current_table, new_table) for groupby in self._groupbys]
        self._havings = self._havings.replace_table(current_table, new_table) if self._havings else None
        self._qualifys = self._qualifys.replace_table(current_table, new_table) if self._qualifys else None
        self._orderbys = [
            (orderby[0].replace_table(current_table, new_table), orderby[1]) for orderby in self._orderbys
        ]
        self._joins = [join.replace_table(current_table, new_table) for join in self._joins]

        if current_table in self._select_star_tables:
            self._select_star_tables.remove(current_table)
            self._select_star_tables.add(new_table)

    @builder
    def with_(self, selectable: Selectable, name: str) -> None:
        t = AliasedQuery(name, selectable)
        self._with.append(t)

    @builder
    def into(self, table: str | Table) -> None:
        if self._insert_table is not None:
            raise AttributeError("'Query' object has no attribute '%s'" % "into")

        if self._selects:
            self._select_into = True

        self._insert_table = table if isinstance(table, Table) else Table(table)
        self._insert_select_mapping = None

    @builder
    def select(self, *terms: Any) -> None:
        for term in terms:
            if isinstance(term, Field):
                self._select_field(term)
            elif isinstance(term, str):
                self._select_field_str(term)
            elif isinstance(term, (Function, ArithmeticExpression)):
                self._select_other(term)
            else:
                self._select_other(self.wrap_constant(term, wrapper_cls=self._wrapper_cls))

    @builder
    def delete(self) -> None:
        if self._delete_from or self._selects or self._update_table:
            raise AttributeError("'Query' object has no attribute '%s'" % "delete")

        self._delete_from = True

    @builder
    def update(self, table: str | Table) -> None:
        if self._update_table is not None or self._selects or self._delete_from:
            raise AttributeError("'Query' object has no attribute '%s'" % "update")

        self._update_table = table if isinstance(table, Table) else Table(table)

    @builder
    def columns(self, *terms: Any) -> None:
        if self._insert_table is None:
            raise AttributeError("'Query' object has no attribute '%s'" % "insert")

        if terms and isinstance(terms[0], (list, tuple)):
            terms = terms[0]

        for term in terms:
            if isinstance(term, str):
                term = Field(term, table=self._insert_table)
            self._columns.append(term)

    @builder
    def insert_select_mapping(
        self,
        *mappings: Any,
        required: Sequence[str] | None = None,
        validate: bool = True,
        source: QueryBuilder | _SetOperation | None = None,
    ) -> None:
        """Declare a target-to-source mapping for an ``INSERT ... SELECT``.

        The mapping is applied when the query is rendered. Target columns which
        are not mapped are omitted from the INSERT column list so that the
        database default (for example a generated ingestion batch) applies.

        A ``required`` target column which is missing from the mapping raises
        :class:`~pypika.utils.MissingRequiredColumn` before any SQL is written.

        :param mappings:
            ``InsertColumn`` instances, ``(column, source)`` pairs, dictionaries,
            or plain target column names. A plain name maps the target column to
            the source output of the same name.
        :param required:
            Additional target columns which must be present in the mapping.
        :param validate:
            When ``False``, required columns are not checked while rendering.
        :param source:
            The merged source query, when it is not the query's FROM clause.
        """
        if isinstance(mappings[0] if mappings else None, InsertSelectMapping):
            self._insert_select_mapping = (
                mappings[0] if source is None else mappings[0].with_source(source)
            )
        else:
            self._insert_select_mapping = InsertSelectMapping(
                *mappings,
                required=required,
                validate=validate,
                source=source,
            )

    @builder
    def map_columns(
        self,
        *mappings: Any,
        required: Sequence[str] | None = None,
        validate: bool = True,
        source: QueryBuilder | _SetOperation | None = None,
    ) -> None:
        """Alias of :meth:`insert_select_mapping`."""
        return self.insert_select_mapping(
            *mappings,
            required=required,
            validate=validate,
            source=source,
        )

    @builder
    def insert_columns(
        self,
        *mappings: Any,
        required: Sequence[str] | None = None,
        validate: bool = True,
        source: QueryBuilder | _SetOperation | None = None,
    ) -> None:
        """Alias of :meth:`insert_select_mapping`."""
        return self.insert_select_mapping(
            *mappings,
            required=required,
            validate=validate,
            source=source,
        )

    @builder
    def insert(self, *terms: Any) -> None:
        self._apply_terms(*terms)
        self._replace = False

    @builder
    def replace(self, *terms: Any) -> None:
        self._apply_terms(*terms)
        self._replace = True

    @builder
    def force_index(self, term: str | Index, *terms: str | Index) -> None:
        for t in (term, *terms):
            if isinstance(t, Index):
                self._force_indexes.append(t)
            elif isinstance(t, str):
                self._force_indexes.append(Index(t))

    @builder
    def use_index(self, term: str | Index, *terms: str | Index) -> None:
        for t in (term, *terms):
            if isinstance(t, Index):
                self._use_indexes.append(t)
            elif isinstance(t, str):
                self._use_indexes.append(Index(t))

    @builder
    def distinct(self) -> None:
        self._distinct = True

    @builder
    def for_update(self) -> None:
        self._for_update = True

    @builder
    def ignore(self) -> None:
        self._ignore = True

    @builder
    def prewhere(self, criterion: Criterion) -> None:
        if not self._validate_table(criterion):
            self._foreign_table = True

        if self._prewheres:
            self._prewheres &= criterion
        else:
            self._prewheres = criterion

    @builder
    def where(self, criterion: Term | EmptyCriterion) -> None:
        if isinstance(criterion, EmptyCriterion):
            return

        if not self._validate_table(criterion):
            self._foreign_table = True

        if self._wheres:
            self._wheres &= criterion
        else:
            self._wheres = criterion

    @builder
    def having(self, criterion: Term | EmptyCriterion) -> None:
        if isinstance(criterion, EmptyCriterion):
            return

        if self._havings:
            self._havings &= criterion
        else:
            self._havings = criterion

    @builder
    def qualify(self, criterion: Term | EmptyCriterion) -> None:
        if isinstance(criterion, EmptyCriterion):
            return

        if self._qualifys:
            self._qualifys &= criterion
        else:
            self._qualifys = criterion

    @builder
    def groupby(self, *terms: str | int | Term) -> None:
        for term in terms:
            if isinstance(term, str):
                term = Field(term, table=self._from[0])
            elif isinstance(term, int):
                term = Field(str(term), table=self._from[0]).wrap_constant(term)

            self._groupbys.append(term)

    @builder
    def with_totals(self) -> None:
        self._with_totals = True

    @builder
    def rollup(self, *terms: list | tuple | set | Term, **kwargs: Any) -> None:
        for_mysql = "mysql" == kwargs.get("vendor")

        if self._mysql_rollup:
            raise AttributeError("'Query' object has no attribute '%s'" % "rollup")

        terms = [Tuple(*term) if isinstance(term, (list, tuple, set)) else term for term in terms]

        if for_mysql:
            # MySQL rolls up all of the dimensions always
            if not terms and not self._groupbys:
                raise RollupException(
                    "At least one group is required. Call Query.groupby(term) or pass" "as parameter to rollup."
                )

            self._mysql_rollup = True
            self._groupbys += terms

        elif 0 < len(self._groupbys) and isinstance(self._groupbys[-1], Rollup):
            # If a rollup was added last, then append the new terms to the previous rollup
            self._groupbys[-1].args += terms

        else:
            self._groupbys.append(Rollup(*terms))

    @builder
    def orderby(self, *fields: Any, **kwargs: Any) -> None:
        for field in fields:
            field = Field(field, table=self._from[0]) if isinstance(field, str) else self.wrap_constant(field)

            self._orderbys.append((field, kwargs.get("order")))

    @builder
    def join(
        self, item: Table | QueryBuilder | AliasedQuery | Selectable, how: JoinType = JoinType.inner
    ) -> Joiner[Self]:
        if isinstance(item, Table):
            return Joiner(self, item, how, type_label="table")

        elif isinstance(item, QueryBuilder):
            if item.alias is None:
                self._tag_subquery(item)
            return Joiner(self, item, how, type_label="subquery")

        elif isinstance(item, AliasedQuery):
            return Joiner(self, item, how, type_label="table")

        elif isinstance(item, Selectable):
            return Joiner(self, item, how, type_label="subquery")

        raise ValueError("Cannot join on type '%s'" % type(item))

    def inner_join(self, item: Table | QueryBuilder | AliasedQuery) -> Joiner[Self]:
        return self.join(item, JoinType.inner)

    def left_join(self, item: Table | QueryBuilder | AliasedQuery) -> Joiner[Self]:
        return self.join(item, JoinType.left)

    def left_outer_join(self, item: Table | QueryBuilder | AliasedQuery) -> Joiner[Self]:
        return self.join(item, JoinType.left_outer)

    def right_join(self, item: Table | QueryBuilder | AliasedQuery) -> Joiner[Self]:
        return self.join(item, JoinType.right)

    def right_outer_join(self, item: Table | QueryBuilder | AliasedQuery) -> Joiner[Self]:
        return self.join(item, JoinType.right_outer)

    def outer_join(self, item: Table | QueryBuilder | AliasedQuery) -> Joiner[Self]:
        return self.join(item, JoinType.outer)

    def full_outer_join(self, item: Table | QueryBuilder | AliasedQuery) -> Joiner[Self]:
        return self.join(item, JoinType.full_outer)

    def cross_join(self, item: Table | QueryBuilder | AliasedQuery) -> Joiner[Self]:
        return self.join(item, JoinType.cross)

    def hash_join(self, item: Table | QueryBuilder | AliasedQuery) -> Joiner[Self]:
        return self.join(item, JoinType.hash)

    @builder
    def limit(self, limit: int) -> None:
        self._limit = limit

    @builder
    def offset(self, offset: int) -> None:
        self._offset = offset

    @builder
    def union(self, other: QueryBuilder | _SetOperation) -> _SetOperation:
        return _SetOperation(self, other, SetOperation.union, wrapper_cls=self._wrapper_cls)

    @builder
    def union_all(self, other: QueryBuilder | _SetOperation) -> _SetOperation:
        return _SetOperation(self, other, SetOperation.union_all, wrapper_cls=self._wrapper_cls)

    @builder
    def intersect(self, other: QueryBuilder | _SetOperation) -> _SetOperation:
        return _SetOperation(self, other, SetOperation.intersect, wrapper_cls=self._wrapper_cls)

    @builder
    def except_of(self, other: QueryBuilder | _SetOperation) -> _SetOperation:
        return _SetOperation(self, other, SetOperation.except_of, wrapper_cls=self._wrapper_cls)

    @builder
    def minus(self, other: QueryBuilder | _SetOperation) -> _SetOperation:
        return _SetOperation(self, other, SetOperation.minus, wrapper_cls=self._wrapper_cls)

    @builder
    def set(self, field: Field | str, value: Any) -> None:
        field = Field(field) if not isinstance(field, Field) else field
        if not isinstance(value, Term):
            value = self.wrap_constant(value, wrapper_cls=self._wrapper_cls)
        self._updates.append((field, value))

    def __add__(self, other: QueryBuilder | _SetOperation) -> _SetOperation:
        return self.union(other)

    def __mul__(self, other: QueryBuilder | _SetOperation) -> _SetOperation:
        return self.union_all(other)

    def __sub__(self, other: QueryBuilder | _SetOperation) -> _SetOperation:
        return self.minus(other)

    @builder
    def slice(self, slice: slice) -> None:
        self._offset = slice.start
        self._limit = slice.stop

    def __getitem__(self, item: Any) -> QueryBuilder | Field:
        if not isinstance(item, slice):
            return super().__getitem__(item)
        return self.slice(item)

    @staticmethod
    def _list_aliases(field_set: Sequence[Field], quote_char: str | None = None) -> list[str]:
        return [field.alias or field.get_sql(quote_char=quote_char) for field in field_set]

    def _select_field_str(self, term: str) -> None:
        if 0 == len(self._from):
            raise QueryException(f"Cannot select {term}, no FROM table specified.")

        if term == "*":
            self._select_star = True
            self._selects = [select for select in self._selects if isinstance(select, _StarWithExclusions)] + [Star()]
            return

        self._select_field(Field(term, table=self._from[0]))

    def _select_field(self, term: Field) -> None:
        if self._select_star:
            # Do not add select terms after a star is selected
            return

        if term.table in self._select_star_tables:
            # Do not add select terms for table after a table star is selected
            return

        if isinstance(term, Star):
            self._selects = [
                select for select in self._selects if not hasattr(select, "table") or term.table != select.table
            ]
            self._select_star_tables.add(term.table)

        self._selects.append(term)

    def _select_other(self, function: Function) -> None:
        self._selects.append(function)

    def fields_(self) -> list[Field]:
        # Don't return anything here. Subqueries have their own fields.
        return []

    def do_join(self, join: Join) -> None:
        base_tables = self._from + [self._update_table] + self._with
        join.validate(base_tables, self._joins)

        table_in_query = any(isinstance(clause, Table) and join.item in base_tables for clause in base_tables)
        if isinstance(join.item, Table) and join.item.alias is None and table_in_query:
            # On the odd chance that we join the same table as the FROM table and don't set an alias
            # FIXME only works once
            join.item.alias = join.item._table_name + "2"

        self._joins.append(join)

    def is_joined(self, table: Table) -> bool:
        return any(table == join.item for join in self._joins)

    def _validate_table(self, term: Term) -> bool:
        """
        Returns False if the term references a table not already part of the
        FROM clause or JOINS and True otherwise.
        """
        base_tables = self._from + [self._update_table]

        for field in term.fields_():
            table_in_base_tables = field.table in base_tables
            table_in_joins = field.table in [join.item for join in self._joins]
            if all(
                [
                    field.table is not None,
                    not table_in_base_tables,
                    not table_in_joins,
                    field.table != self._update_table,
                ]
            ):
                return False
        return True

    def _tag_subquery(self, subquery: QueryBuilder) -> None:
        subquery.alias = "sq%d" % self._subquery_count
        self._subquery_count += 1

    def _apply_terms(self, *terms: Any) -> None:
        """
        Handy function for INSERT and REPLACE statements in order to check if
        terms are introduced and how append them to `self._values`
        """
        if self._insert_table is None:
            raise AttributeError("'Query' object has no attribute '%s'" % "insert")

        if not terms:
            return

        if not isinstance(terms[0], (list, tuple, set)):
            terms = [terms]

        for values in terms:
            self._values.append([value if isinstance(value, Term) else self.wrap_constant(value) for value in values])

    def __str__(self) -> str:
        return self.get_sql(dialect=self.dialect)

    def __repr__(self) -> str:
        return self.__str__()

    def __eq__(self, other: QueryBuilder) -> bool:
        if not isinstance(other, QueryBuilder):
            return False

        if not self.alias == other.alias:
            return False

        return True

    def __ne__(self, other: QueryBuilder) -> bool:
        return not self.__eq__(other)

    def __hash__(self) -> int:
        return hash(self.alias) + sum(hash(clause) for clause in self._from)

    def _set_kwargs_defaults(self, kwargs: dict) -> None:
        kwargs.setdefault("quote_char", self.QUOTE_CHAR)
        kwargs.setdefault("secondary_quote_char", self.SECONDARY_QUOTE_CHAR)
        kwargs.setdefault("alias_quote_char", self.ALIAS_QUOTE_CHAR)
        kwargs.setdefault("as_keyword", self.as_keyword)
        kwargs.setdefault("dialect", self.dialect)

    def get_sql(self, with_alias: bool = False, subquery: bool = False, **kwargs: Any) -> str:
        self._set_kwargs_defaults(kwargs)
        if not (self._selects or self._insert_table or self._delete_from or self._update_table):
            return ""
        if self._insert_table and not (self._selects or self._values or self._insert_select_mapping):
            return ""
        if self._update_table and not self._updates:
            return ""

        has_joins = bool(self._joins)
        has_multiple_from_clauses = 1 < len(self._from)
        has_subquery_from_clause = 0 < len(self._from) and isinstance(self._from[0], QueryBuilder)
        has_reference_to_foreign_table = self._foreign_table
        has_update_from = self._update_table and self._from

        kwargs["with_namespace"] = any(
            [
                has_joins,
                has_multiple_from_clauses,
                has_subquery_from_clause,
                has_reference_to_foreign_table,
                has_update_from,
            ]
        )

        if self._update_table:
            querystring = self._with_sql(**kwargs) if self._with else ""

            querystring += self._update_sql(**kwargs)

            if self._joins:
                querystring += " " + " ".join(join.get_sql(**kwargs) for join in self._joins)

            querystring += self._set_sql(**kwargs)

            if self._from:
                querystring += self._from_sql(**kwargs)

            if self._wheres:
                querystring += self._where_sql(**kwargs)

            if self._limit is not None:
                querystring += self._limit_sql()

            return querystring

        if self._delete_from:
            querystring = self._with_sql(**kwargs) if self._with else ""

            querystring += self._delete_sql(**kwargs)

        elif not self._select_into and self._insert_table:
            querystring = self._with_sql(**kwargs) if self._with else ""

            if self._replace:
                querystring += self._replace_sql(**kwargs)
            else:
                querystring += self._insert_sql(**kwargs)

            mapping = self._insert_select_mapping
            if mapping is not None and not self._values:
                columns_sql, select_sql = self._mapped_select_sql(mapping, **kwargs)
                return querystring + columns_sql + " " + select_sql

            if self._columns:
                querystring += self._columns_sql(**kwargs)

            if self._values:
                querystring += self._values_sql(**kwargs)
                return querystring
            else:
                querystring += " " + self._select_sql(**kwargs)

        else:
            querystring = self._with_sql(**kwargs) if self._with else ""

            querystring += self._select_sql(**kwargs)

            if self._insert_table:
                querystring += self._into_sql(**kwargs)

        if self._from:
            querystring += self._from_sql(**kwargs)

        if self._using:
            querystring += self._using_sql(**kwargs)

        if self._force_indexes:
            querystring += self._force_index_sql(**kwargs)

        if self._use_indexes:
            querystring += self._use_index_sql(**kwargs)

        if self._joins:
            querystring += " " + " ".join(join.get_sql(**kwargs) for join in self._joins)

        if self._prewheres:
            querystring += self._prewhere_sql(**kwargs)

        if self._wheres:
            querystring += self._where_sql(**kwargs)

        if self._groupbys:
            querystring += self._group_sql(**kwargs)
            if self._mysql_rollup:
                querystring += self._rollup_sql()

        if self._havings:
            querystring += self._having_sql(**kwargs)

        if self._qualifys:
            querystring += self._qualify_sql(**kwargs)

        if self._orderbys:
            querystring += self._orderby_sql(**kwargs)

        querystring = self._apply_pagination(querystring, **kwargs)

        if self._for_update:
            querystring += self._for_update_sql(**kwargs)

        if subquery:
            querystring = "({query})".format(query=querystring)

        if with_alias:
            kwargs['alias_quote_char'] = (
                self.ALIAS_QUOTE_CHAR if self.QUERY_ALIAS_QUOTE_CHAR is None else self.QUERY_ALIAS_QUOTE_CHAR
            )
            return format_alias_sql(querystring, self.alias, **kwargs)

        return querystring

    def _apply_pagination(self, querystring: str, **kwargs) -> str:
        if self._limit is not None:
            querystring += self._limit_sql()

        if self._offset:
            querystring += self._offset_sql()

        return querystring

    def _with_sql(self, **kwargs: Any) -> str:
        return "WITH " + ",".join(
            clause.name + " AS (" + clause.get_sql(subquery=False, with_alias=False, **kwargs) + ") "
            for clause in self._with
        )

    def _distinct_sql(self, **kwargs: Any) -> str:
        distinct = 'DISTINCT ' if self._distinct else ''

        return distinct

    def _for_update_sql(self, **kwargs) -> str:
        for_update = ' FOR UPDATE' if self._for_update else ''

        return for_update

    def _select_sql(self, **kwargs: Any) -> str:
        return "SELECT {distinct}{select}".format(
            distinct=self._distinct_sql(**kwargs),
            select=",".join(term.get_sql(with_alias=True, subquery=True, **kwargs) for term in self._selects),
        )

    def _mapped_select_source(self) -> QueryBuilder | _SetOperation | None:
        if self._selects:
            return self
        if self._from and isinstance(self._from[0], (QueryBuilder, _SetOperation)):
            return self._from[0]
        return None

    def _mapped_select_sql(self, mapping: InsertSelectMapping, **kwargs: Any) -> tuple[str, str]:
        source = mapping.source
        if source is None:
            source = self._mapped_select_source()
        if source is None:
            raise InsertSelectException(
                "An INSERT SELECT mapping requires a source query or a projection to map from"
            )

        if source is self:
            return self._mapped_projection_sql(mapping, **kwargs)
        return self._mapped_source_sql(source, mapping, **kwargs)

    def _mapped_projection_sql(
        self, mapping: InsertSelectMapping, **kwargs: Any
    ) -> tuple[str, str]:
        """Render a mapping over this builder's own SELECT projection.

        Nothing is aliased here: the mapped terms are re-emitted verbatim and
        the builder's FROM/JOIN/WHERE clauses are preserved untouched.
        """
        source_columns = _source_outputs(self)
        resolved = mapping.validate_for(source_columns)
        columns_sql = self._mapped_columns_sql(resolved, **kwargs)

        select_terms = [NullValue() if entry.is_null else output.term for entry, output in resolved]
        select_sql = "SELECT {distinct}{select}".format(
            distinct=self._distinct_sql(**kwargs),
            select=",".join(term.get_sql(with_alias=True, subquery=True, **kwargs) for term in select_terms),
        )

        from_sql = ""
        if self._from:
            from_sql = self._from_sql(**kwargs)
        if self._using:
            from_sql += self._using_sql(**kwargs)
        if self._joins:
            from_sql += " " + " ".join(join.get_sql(**kwargs) for join in self._joins)
        if self._wheres:
            from_sql += self._where_sql(**kwargs)
        if self._groupbys:
            from_sql += self._group_sql(**kwargs)
        if self._havings:
            from_sql += self._having_sql(**kwargs)
        if self._orderbys:
            from_sql += self._orderby_sql(**kwargs)

        return columns_sql, select_sql + from_sql

    def _mapped_source_sql(
        self,
        source: QueryBuilder | _SetOperation,
        mapping: InsertSelectMapping,
        **kwargs: Any,
    ) -> tuple[str, str]:
        source_columns = _source_outputs(source)
        resolved = mapping.validate_for(source_columns)
        columns_sql = self._mapped_columns_sql(resolved, **kwargs)

        used: set[str] = set()
        aliases = [
            _unique_source_alias(output.name, position, used)
            for position, output in enumerate(source_columns.outputs)
        ]
        aliased_source, source_alias = _alias_source_outputs(source, aliases)
        from_source = Table(source_alias)

        select_terms = [
            NullValue()
            if entry.is_null
            else Field(aliases[output.resolved_position], table=from_source)
            for entry, output in resolved
        ]
        select_sql = self._mapped_select_clause(select_terms, **dict(kwargs, with_namespace=True))

        if isinstance(source, _SetOperation):
            source_sql = aliased_source.get_sql(
                subquery=True,
                with_alias=False,
                **{key: value for key, value in kwargs.items() if key not in ("with_alias", "subquery")},
            )
            from_sql = " FROM {source} AS {alias}".format(
                source=source_sql, alias=format_quotes(source_alias, kwargs.get("quote_char"))
            )
        else:
            if aliased_source.alias != source_alias:
                aliased_source.alias = source_alias
            from_sql = " FROM {source}".format(
                source=aliased_source.get_sql(
                    subquery=True,
                    with_alias=True,
                    **{key: value for key, value in kwargs.items() if key not in ("with_alias", "subquery")},
                )
            )

        return columns_sql, select_sql + from_sql

    def _mapped_columns_sql(self, resolved: Sequence[tuple[InsertColumn, SourceOutput]], **kwargs: Any) -> str:
        return " ({columns})".format(
            columns=",".join(
                entry.column.get_sql(with_namespace=False, **kwargs)
                if isinstance(entry.column, Field)
                else format_quotes(entry.column_name, kwargs.get("quote_char"))
                for entry, _ in resolved
            )
        )

    def _mapped_select_clause(self, terms: Sequence[Term], **kwargs: Any) -> str:
        return "SELECT {distinct}{select}".format(
            distinct=self._distinct_sql(**kwargs),
            select=",".join(term.get_sql(with_alias=True, subquery=True, **kwargs) for term in terms),
        )

    def _insert_sql(self, **kwargs: Any) -> str:
        return "INSERT {ignore}INTO {table}".format(
            table=self._insert_table.get_sql(**kwargs),
            ignore="IGNORE " if self._ignore else "",
        )

    def _replace_sql(self, **kwargs: Any) -> str:
        return "REPLACE INTO {table}".format(
            table=self._insert_table.get_sql(**kwargs),
        )

    @staticmethod
    def _delete_sql(**kwargs: Any) -> str:
        return "DELETE"

    def _update_sql(self, **kwargs: Any) -> str:
        return "UPDATE {table}".format(table=self._update_table.get_sql(**kwargs))

    def _columns_sql(self, with_namespace: bool = False, **kwargs: Any) -> str:
        """
        SQL for Columns clause for INSERT queries
        :param with_namespace:
            Remove from kwargs, never format the column terms with namespaces since only one table can be inserted into
        """
        return " ({columns})".format(
            columns=",".join(term.get_sql(with_namespace=False, **kwargs) for term in self._columns)
        )

    def _values_sql(self, **kwargs: Any) -> str:
        return " VALUES ({values})".format(
            values="),(".join(
                ",".join(term.get_sql(with_alias=True, subquery=True, **kwargs) for term in row) for row in self._values
            )
        )

    def _into_sql(self, **kwargs: Any) -> str:
        return " INTO {table}".format(
            table=self._insert_table.get_sql(with_alias=False, **kwargs),
        )

    def _from_sql(self, with_namespace: bool = False, **kwargs: Any) -> str:
        return " FROM {selectable}".format(
            selectable=",".join(clause.get_sql(subquery=True, with_alias=True, **kwargs) for clause in self._from)
        )

    def _using_sql(self, with_namespace: bool = False, **kwargs: Any) -> str:
        return " USING {selectable}".format(
            selectable=",".join(clause.get_sql(subquery=True, with_alias=True, **kwargs) for clause in self._using)
        )

    def _force_index_sql(self, **kwargs: Any) -> str:
        return " FORCE INDEX ({indexes})".format(
            indexes=",".join(index.get_sql(**kwargs) for index in self._force_indexes),
        )

    def _use_index_sql(self, **kwargs: Any) -> str:
        return " USE INDEX ({indexes})".format(
            indexes=",".join(index.get_sql(**kwargs) for index in self._use_indexes),
        )

    def _prewhere_sql(self, quote_char: str | None = None, **kwargs: Any) -> str:
        return " PREWHERE {prewhere}".format(
            prewhere=self._prewheres.get_sql(quote_char=quote_char, subquery=True, **kwargs)
        )

    def _where_sql(self, quote_char: str | None = None, **kwargs: Any) -> str:
        return " WHERE {where}".format(where=self._wheres.get_sql(quote_char=quote_char, subquery=True, **kwargs))

    def _group_sql(
        self,
        quote_char: str | None = None,
        alias_quote_char: str | None = None,
        groupby_alias: bool = True,
        **kwargs: Any,
    ) -> str:
        """
        Produces the GROUP BY part of the query.  This is a list of fields. The clauses are stored in the query under
        self._groupbys as a list fields.

        If an groupby field is used in the select clause,
        determined by a matching alias, and the groupby_alias is set True
        then the GROUP BY clause will use the alias,
        otherwise the entire field will be rendered as SQL.
        """
        clauses = []
        selected_aliases = {s.alias for s in self._selects}
        for field in self._groupbys:
            if groupby_alias and field.alias and field.alias in selected_aliases:
                clauses.append(format_quotes(field.alias, alias_quote_char or quote_char))
            else:
                clauses.append(field.get_sql(quote_char=quote_char, alias_quote_char=alias_quote_char, **kwargs))

        sql = " GROUP BY {groupby}".format(groupby=",".join(clauses))

        if self._with_totals:
            return sql + " WITH TOTALS"

        return sql

    def _orderby_sql(
        self,
        quote_char: str | None = None,
        alias_quote_char: str | None = None,
        orderby_alias: bool = True,
        **kwargs: Any,
    ) -> str:
        """
        Produces the ORDER BY part of the query.  This is a list of fields and possibly their directionality, ASC or
        DESC. The clauses are stored in the query under self._orderbys as a list of tuples containing the field and
        directionality (which can be None).

        If an order by field is used in the select clause,
        determined by a matching, and the orderby_alias
        is set True then the ORDER BY clause will use
        the alias, otherwise the field will be rendered as SQL.
        """
        clauses = []
        selected_aliases = {s.alias for s in self._selects}
        for field, directionality in self._orderbys:
            term = (
                format_quotes(field.alias, alias_quote_char or quote_char)
                if orderby_alias and field.alias and field.alias in selected_aliases
                else field.get_sql(quote_char=quote_char, alias_quote_char=alias_quote_char, **kwargs)
            )

            clauses.append(
                "{term} {orient}".format(term=term, orient=directionality.value) if directionality is not None else term
            )

        return " ORDER BY {orderby}".format(orderby=",".join(clauses))

    def _rollup_sql(self) -> str:
        return " WITH ROLLUP"

    def _having_sql(self, quote_char: str | None = None, **kwargs: Any) -> str:
        return " HAVING {having}".format(having=self._havings.get_sql(quote_char=quote_char, **kwargs))

    def _qualify_sql(self, quote_char: str | None = None, **kwargs: Any) -> str:
        return " QUALIFY {qualify}".format(qualify=self._qualifys.get_sql(quote_char=quote_char, **kwargs))

    def _offset_sql(self) -> str:
        return f" OFFSET {self._offset}"

    def _limit_sql(self) -> str:
        return f" LIMIT {self._limit}"

    def _set_sql(self, **kwargs: Any) -> str:
        return " SET {set}".format(
            set=",".join(
                "{field}={value}".format(
                    field=field.get_sql(**dict(kwargs, with_namespace=False)), value=value.get_sql(**kwargs)
                )
                for field, value in self._updates
            )
        )

    def pipe(self, func, *args, **kwargs):
        """Call a function on the current object and return the result.

        Example usage:

        .. code-block:: python

            from pypika import Query, functions as fn
            from pypika.queries import QueryBuilder

            def rows_by_group(query: QueryBuilder, *groups) -> QueryBuilder:
                return (
                    query
                    .select(*groups, fn.Count("*").as_("n_rows"))
                    .groupby(*groups)
                )

            base_query = Query.from_("table")

            col1_agg = base_query.pipe(rows_by_group, "col1")
            col2_agg = base_query.pipe(rows_by_group, "col2")
            col1_col2_agg = base_query.pipe(rows_by_group, "col1", "col2")

        Makes chaining functions together easier, especially when the functions are
        defined elsewhere. For example, you could define a function that filters
        rows by a date range and then group by a set of columns:


        .. code-block:: python

            from datetime import datetime, timedelta

            from pypika import Field

            def days_since(query: QueryBuilder, n_days: int) -> QueryBuilder:
                return (
                    query
                    .where("date" > fn.Date(datetime.now().date() - timedelta(days=n_days)))
                )

            (
                base_query
                .pipe(days_since, n_days=7)
                .pipe(rows_by_group, "col1", "col2")
            )
        """
        return func(self, *args, **kwargs)


class Joiner(Generic[QB]):
    def __init__(self, query: QB, item: Table | QueryBuilder | AliasedQuery, how: JoinType, type_label: str) -> None:
        self.query = query
        self.item = item
        self.how = how
        self.type_label = type_label

    def on(self, criterion: Criterion | None, collate: str | None = None) -> QB:
        if criterion is None:
            raise JoinException(
                "Parameter 'criterion' is required for a "
                "{type} JOIN but was not supplied.".format(type=self.type_label)
            )

        self.query.do_join(JoinOn(self.item, self.how, criterion, collate))
        return self.query

    def on_field(self, *fields: Any) -> QB:
        if not fields:
            raise JoinException(
                "Parameter 'fields' is required for a " "{type} JOIN but was not supplied.".format(type=self.type_label)
            )

        criterion = None
        for field in fields:
            constituent = Field(field, table=self.query._from[0]) == Field(field, table=self.item)
            criterion = constituent if criterion is None else criterion & constituent

        self.query.do_join(JoinOn(self.item, self.how, criterion))
        return self.query

    def using(self, *fields: Any) -> QB:
        if not fields:
            raise JoinException("Parameter 'fields' is required when joining with a using clause but was not supplied.")

        self.query.do_join(JoinUsing(self.item, self.how, [Field(field) for field in fields]))
        return self.query

    def cross(self) -> QB:
        """Return cross join"""
        self.query.do_join(Join(self.item, JoinType.cross))

        return self.query


class Join:
    def __init__(self, item: Term, how: JoinType) -> None:
        self.item = item
        self.how = how

    def get_sql(self, **kwargs: Any) -> str:
        sql = "JOIN {table}".format(
            table=self.item.get_sql(subquery=True, with_alias=True, **kwargs),
        )

        if self.how.value:
            return "{type} {join}".format(join=sql, type=self.how.value)
        return sql

    def validate(self, _from: Sequence[Table], _joins: Sequence[Table]) -> None:
        pass

    @builder
    def replace_table(self, current_table: Table | None, new_table: Table | None) -> None:
        """
        Replaces all occurrences of the specified table with the new table. Useful when reusing
        fields across queries.

        :param current_table:
            The table to be replaced.
        :param new_table:
            The table to replace with.
        :return:
            A copy of the join with the tables replaced.
        """
        self.item = self.item.replace_table(current_table, new_table)


class JoinOn(Join):
    def __init__(self, item: Term, how: JoinType, criteria: QueryBuilder, collate: str | None = None) -> None:
        super().__init__(item, how)
        self.criterion = criteria
        self.collate = collate

    def get_sql(self, **kwargs: Any) -> str:
        join_sql = super().get_sql(**kwargs)
        return "{join} ON {criterion}{collate}".format(
            join=join_sql,
            criterion=self.criterion.get_sql(subquery=True, **kwargs),
            collate=f" COLLATE {self.collate}" if self.collate else "",
        )

    def validate(self, _from: Sequence[Table], _joins: Sequence[Table]) -> None:
        criterion_tables = set([f.table for f in self.criterion.fields_()])
        available_tables = set(_from) | {join.item for join in _joins} | {self.item}
        missing_tables = criterion_tables - available_tables
        if missing_tables:
            raise JoinException(
                "Invalid join criterion. One field is required from the joined item and "
                "another from the selected table or an existing join.  Found [{tables}]".format(
                    tables=", ".join(map(str, missing_tables))
                )
            )

    @builder
    def replace_table(self, current_table: Table | None, new_table: Table | None) -> None:
        """
        Replaces all occurrences of the specified table with the new table. Useful when reusing
        fields across queries.

        :param current_table:
            The table to be replaced.
        :param new_table:
            The table to replace with.
        :return:
            A copy of the join with the tables replaced.
        """
        self.item = new_table if self.item == current_table else self.item
        self.criterion = self.criterion.replace_table(current_table, new_table)


class JoinUsing(Join):
    def __init__(self, item: Term, how: JoinType, fields: Sequence[Field]) -> None:
        super().__init__(item, how)
        self.fields = fields

    def get_sql(self, **kwargs: Any) -> str:
        join_sql = super().get_sql(**kwargs)
        return "{join} USING ({fields})".format(
            join=join_sql,
            fields=",".join(field.get_sql(**kwargs) for field in self.fields),
        )

    def validate(self, _from: Sequence[Table], _joins: Sequence[Table]) -> None:
        pass

    @builder
    def replace_table(self, current_table: Table | None, new_table: Table | None) -> None:
        """
        Replaces all occurrences of the specified table with the new table. Useful when reusing
        fields across queries.

        :param current_table:
            The table to be replaced.
        :param new_table:
            The table to replace with.
        :return:
            A copy of the join with the tables replaced.
        """
        self.item = new_table if self.item == current_table else self.item
        self.fields = [field.replace_table(current_table, new_table) for field in self.fields]


class CreateQueryBuilder:
    """
    Query builder used to build CREATE queries.
    """

    QUOTE_CHAR = '"'
    SECONDARY_QUOTE_CHAR = "'"
    ALIAS_QUOTE_CHAR = None
    QUERY_CLS = Query

    def __init__(self, dialect: Dialects | None = None) -> None:
        self._create_table = None
        self._temporary = False
        self._unlogged = False
        self._as_select = None
        self._columns = []
        self._period_fors = []
        self._with_system_versioning = False
        self._primary_key = None
        self._uniques = []
        self._if_not_exists = False
        self.dialect = dialect
        self._foreign_key = None
        self._foreign_key_reference_table = None
        self._foreign_key_reference = None
        self._foreign_key_on_update: ReferenceOption = None
        self._foreign_key_on_delete: ReferenceOption = None

    def _set_kwargs_defaults(self, kwargs: dict) -> None:
        kwargs.setdefault("quote_char", self.QUOTE_CHAR)
        kwargs.setdefault("secondary_quote_char", self.SECONDARY_QUOTE_CHAR)
        kwargs.setdefault("dialect", self.dialect)

    @builder
    def create_table(self, table: Table | str) -> None:
        """
        Creates the table.

        :param table:
            An instance of a Table object or a string table name.

        :raises AttributeError:
            If the table is already created.

        :return:
            CreateQueryBuilder.
        """
        if self._create_table:
            raise AttributeError("'Query' object already has attribute create_table")

        self._create_table = table if isinstance(table, Table) else Table(table)

    @builder
    def temporary(self) -> None:
        """
        Makes the table temporary.

        :return:
            CreateQueryBuilder.
        """
        self._temporary = True

    @builder
    def unlogged(self) -> None:
        """
        Makes the table unlogged.

        :return:
            CreateQueryBuilder.
        """
        self._unlogged = True

    @builder
    def with_system_versioning(self) -> None:
        """
        Adds system versioning.

        :return:
            CreateQueryBuilder.
        """
        self._with_system_versioning = True

    @builder
    def columns(self, *columns: str | tuple[str, str] | Column) -> None:
        """
        Adds the columns.

        :param columns:
            Type:  Union[str, TypedTuple[str, str], Column]

            A list of columns.

        :raises AttributeError:
            If the table is an as_select table.

        :return:
            CreateQueryBuilder.
        """
        if self._as_select:
            raise AttributeError("'Query' object already has attribute as_select")

        for column in columns:
            if isinstance(column, str):
                column = Column(column)
            elif isinstance(column, tuple):
                column = Column(column_name=column[0], column_type=column[1])
            self._columns.append(column)

    @builder
    def period_for(self, name, start_column: str | Column, end_column: str | Column) -> None:
        """
        Adds a PERIOD FOR clause.

        :param name:
            The period name.

        :param start_column:
            The column that starts the period.

        :param end_column:
            The column that ends the period.

        :return:
            CreateQueryBuilder.
        """
        self._period_fors.append(PeriodFor(name, start_column, end_column))

    @builder
    def unique(self, *columns: str | Column) -> None:
        """
        Adds a UNIQUE constraint.

        :param columns:
            Type:  Union[str, Column]

            A list of columns.

        :return:
            CreateQueryBuilder.
        """
        self._uniques.append(self._prepare_columns_input(columns))

    @builder
    def primary_key(self, *columns: str | Column) -> None:
        """
        Adds a primary key constraint.

        :param columns:
            Type:  Union[str, Column]

            A list of columns.

        :raises AttributeError:
            If the primary key is already defined.

        :return:
            CreateQueryBuilder.
        """
        if self._primary_key:
            raise AttributeError("'Query' object already has attribute primary_key")
        self._primary_key = self._prepare_columns_input(columns)

    @builder
    def foreign_key(
        self,
        columns: list[str | Column],
        reference_table: str | Table,
        reference_columns: list[str | Column],
        on_delete: ReferenceOption = None,
        on_update: ReferenceOption = None,
    ) -> None:
        """
        Adds a foreign key constraint.

        :param columns:
            Type:  List[Union[str, Column]]

            A list of foreign key columns.

        :param reference_table:
            Type: Union[str, Table]

            The parent table name.

        :param reference_columns:
            Type: List[Union[str, Column]]

            Parent key columns.

        :param on_delete:
            Type: ReferenceOption

            Delete action.

        :param on_update:
            Type: ReferenceOption

            Update option.

        :raises AttributeError:
            If the foreign key is already defined.

        :return:
            CreateQueryBuilder.
        """
        if self._foreign_key:
            raise AttributeError("'Query' object already has attribute foreign_key")
        self._foreign_key = self._prepare_columns_input(columns)
        self._foreign_key_reference_table = reference_table
        self._foreign_key_reference = self._prepare_columns_input(reference_columns)
        self._foreign_key_on_delete = on_delete
        self._foreign_key_on_update = on_update

    @builder
    def as_select(self, query_builder: QueryBuilder) -> None:
        """
        Creates the table from a select statement.

        :param query_builder:
            The query.

        :raises AttributeError:
            If columns have been defined for the table.

        :return:
            CreateQueryBuilder.
        """
        if self._columns:
            raise AttributeError("'Query' object already has attribute columns")

        if not isinstance(query_builder, QueryBuilder):
            raise TypeError("Expected 'item' to be instance of QueryBuilder")

        self._as_select = query_builder

    @builder
    def if_not_exists(self) -> None:
        self._if_not_exists = True

    def get_sql(self, **kwargs: Any) -> str:
        """
        Gets the sql statement string.

        :return: The create table statement.
        :rtype: str
        """
        self._set_kwargs_defaults(kwargs)

        if not self._create_table:
            return ""

        if not self._columns and not self._as_select:
            return ""

        create_table = self._create_table_sql(**kwargs)

        if self._as_select:
            return create_table + self._as_select_sql(**kwargs)

        body = self._body_sql(**kwargs)
        table_options = self._table_options_sql(**kwargs)

        return f"{create_table} ({body}){table_options}"

    def _create_table_sql(self, **kwargs: Any) -> str:
        table_type = ''
        if self._temporary:
            table_type = 'TEMPORARY '
        elif self._unlogged:
            table_type = 'UNLOGGED '

        if_not_exists = ''
        if self._if_not_exists:
            if_not_exists = 'IF NOT EXISTS '

        return "CREATE {table_type}TABLE {if_not_exists}{table}".format(
            table_type=table_type,
            if_not_exists=if_not_exists,
            table=self._create_table.get_sql(**kwargs),
        )

    def _table_options_sql(self, **kwargs) -> str:
        table_options = ""

        if self._with_system_versioning:
            table_options += ' WITH SYSTEM VERSIONING'

        return table_options

    def _column_clauses(self, **kwargs) -> list[str]:
        return [column.get_sql(**kwargs) for column in self._columns]

    def _period_for_clauses(self, **kwargs) -> list[str]:
        return [period_for.get_sql(**kwargs) for period_for in self._period_fors]

    def _unique_key_clauses(self, **kwargs) -> list[str]:
        return [
            "UNIQUE ({unique})".format(unique=",".join(column.get_name_sql(**kwargs) for column in unique))
            for unique in self._uniques
        ]

    def _primary_key_clause(self, **kwargs) -> str:
        return "PRIMARY KEY ({columns})".format(
            columns=",".join(column.get_name_sql(**kwargs) for column in self._primary_key)
        )

    def _foreign_key_clause(self, **kwargs) -> str:
        clause = "FOREIGN KEY ({columns}) REFERENCES {table_name} ({reference_columns})".format(
            columns=",".join(column.get_name_sql(**kwargs) for column in self._foreign_key),
            table_name=self._foreign_key_reference_table.get_sql(**kwargs),
            reference_columns=",".join(column.get_name_sql(**kwargs) for column in self._foreign_key_reference),
        )
        if self._foreign_key_on_delete:
            clause += " ON DELETE " + self._foreign_key_on_delete.value
        if self._foreign_key_on_update:
            clause += " ON UPDATE " + self._foreign_key_on_update.value

        return clause

    def _body_sql(self, **kwargs) -> str:
        clauses = self._column_clauses(**kwargs)
        clauses += self._period_for_clauses(**kwargs)
        clauses += self._unique_key_clauses(**kwargs)

        if self._primary_key:
            clauses.append(self._primary_key_clause(**kwargs))
        if self._foreign_key:
            clauses.append(self._foreign_key_clause(**kwargs))

        return ",".join(clauses)

    def _as_select_sql(self, **kwargs: Any) -> str:
        return " AS ({query})".format(
            query=self._as_select.get_sql(**kwargs),
        )

    def _prepare_columns_input(self, columns: list[str | Column]) -> list[Column]:
        return [(column if isinstance(column, Column) else Column(column)) for column in columns]

    def __str__(self) -> str:
        return self.get_sql()

    def __repr__(self) -> str:
        return self.__str__()


class CreateIndexBuilder:
    def __init__(self) -> None:
        self._index = None
        self._columns = []
        self._table = None
        self._wheres = None
        self._is_unique = False
        self._if_not_exists = False

    @builder
    def create_index(self, index: str | Index) -> None:
        self._index = index

    @builder
    def columns(self, *columns: str | tuple[str, str] | Column) -> None:
        for column in columns:
            if isinstance(column, str):
                column = Column(column)
            elif isinstance(column, tuple):
                column = Column(column_name=column[0], column_type=column[1])
            self._columns.append(column)

    @builder
    def on(self, table: Table | str) -> None:
        self._table = table

    @builder
    def where(self, criterion: Term | EmptyCriterion) -> None:
        """
        Partial index where clause.
        """
        if self._wheres:
            self._wheres &= criterion
        else:
            self._wheres = criterion

    @builder
    def unique(self) -> None:
        self._is_unique = True

    @builder
    def if_not_exists(self) -> None:
        self._if_not_exists = True

    def get_sql(self) -> str:
        if not self._columns or len(self._columns) == 0:
            raise AttributeError("Cannot create index without columns")
        if not self._table:
            raise AttributeError("Cannot create index without table")
        columns_str = ", ".join([c.name for c in self._columns])
        unique_str = "UNIQUE" if self._is_unique else ""
        if_not_exists_str = "IF NOT EXISTS" if self._if_not_exists else ""
        base_sql = f"CREATE {unique_str} INDEX {if_not_exists_str} {self._index} ON {self._table}({columns_str})"
        if self._wheres:
            base_sql += f" WHERE {self._wheres}"
        return base_sql.replace("  ", " ")

    def __str__(self) -> str:
        return self.get_sql()

    def __repr__(self) -> str:
        return self.__str__()


class DropQueryBuilder:
    """
    Query builder used to build DROP queries.
    """

    QUOTE_CHAR = '"'
    SECONDARY_QUOTE_CHAR = "'"
    ALIAS_QUOTE_CHAR = None
    QUERY_CLS = Query

    def __init__(self, dialect: Dialects | None = None) -> None:
        self._drop_target_kind = None
        self._drop_target: Database | Table | str = ""
        self._if_exists = None
        self.dialect = dialect

    def _set_kwargs_defaults(self, kwargs: dict) -> None:
        kwargs.setdefault("quote_char", self.QUOTE_CHAR)
        kwargs.setdefault("secondary_quote_char", self.SECONDARY_QUOTE_CHAR)
        kwargs.setdefault("dialect", self.dialect)

    @builder
    def drop_database(self, database: Database | str) -> None:
        target = database if isinstance(database, Database) else Database(database)
        self._set_target('DATABASE', target)

    @builder
    def drop_table(self, table: Table | str) -> None:
        target = table if isinstance(table, Table) else Table(table)
        self._set_target('TABLE', target)

    @builder
    def drop_user(self, user: str) -> None:
        self._set_target('USER', user)

    @builder
    def drop_view(self, view: str) -> None:
        self._set_target('VIEW', view)

    @builder
    def drop_index(self, index: str) -> None:
        self._set_target('INDEX', index)

    @builder
    def if_exists(self) -> None:
        self._if_exists = True

    def _set_target(self, kind: str, target: Database | Table | str) -> None:
        if self._drop_target:
            raise AttributeError("'DropQuery' object already has attribute drop_target")
        self._drop_target_kind = kind
        self._drop_target = target

    def get_sql(self, **kwargs: Any) -> str:
        self._set_kwargs_defaults(kwargs)

        if_exists = 'IF EXISTS ' if self._if_exists else ''
        target_name: str = ""

        if isinstance(self._drop_target, (Database, Table)):
            target_name = self._drop_target.get_sql(**kwargs)
        else:
            target_name = format_quotes(self._drop_target, self.QUOTE_CHAR)

        return "DROP {kind} {if_exists}{name}".format(
            kind=self._drop_target_kind, if_exists=if_exists, name=target_name
        )

    def __str__(self) -> str:
        return self.get_sql()

    def __repr__(self) -> str:
        return self.__str__()
