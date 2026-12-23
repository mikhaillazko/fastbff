"""SQLAlchemy row projection. The executor owns final DTO validation."""

from collections.abc import Mapping
from typing import Any
from typing import overload
from warnings import warn

from pydantic import TypeAdapter
from sqlalchemy import Select
from sqlalchemy import bindparam
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.sql import FromClause

from fastbff.composition.projection import SourceSelection
from fastbff.exceptions import SourceSelectionError

type Row = dict[str, Any]


def select_page(
    source: FromClause,
    selection: SourceSelection,
    *,
    columns: tuple[str, ...],
    filters: Mapping[str, object] | None = None,
    order_by: tuple[str, ...] = (),
    limit: int | None = None,
    offset: int = 0,
) -> Select:
    """Build a flat SELECT using an explicit set of source columns.

    Filters are equalities. Prefix a raw column with '-' to sort descending.
    Add authorization predicates with .where() on the returned statement.
    """
    if not isinstance(source, FromClause):
        raise SourceSelectionError('Use a table, join or explicit subquery as the page source.')
    if not isinstance(columns, tuple) or not columns:
        raise SourceSelectionError('Supply a nonempty tuple of unique source columns.')
    for key in columns:
        if not isinstance(key, str) or key not in source.c:
            raise SourceSelectionError(f'Unknown source column {key!r}.')
    allowed = frozenset(columns)
    if len(allowed) != len(columns):
        raise SourceSelectionError('Supply unique source columns.')
    selected = columns if selection.columns is None else selection.columns
    if not selected:
        raise SourceSelectionError('A page needs at least one selected source column.')
    for key in selected:
        if key not in allowed:
            raise SourceSelectionError(f'Required source column {key!r} is unavailable.')

    def check_local(key: str) -> None:
        if not isinstance(key, str) or key in selection.derived or '.' in key or key not in allowed:
            raise SourceSelectionError(f'Filtering and ordering require a local source column, received {key!r}.')

    if limit is not None and (type(limit) is not int or limit < 0):
        raise SourceSelectionError('limit must be a nonnegative integer or None.')
    if type(offset) is not int or offset < 0:
        raise SourceSelectionError('offset must be a nonnegative integer.')
    if not isinstance(order_by, tuple) or not all(isinstance(item, str) for item in order_by):
        raise SourceSelectionError('order_by must be a tuple of source column names.')
    if (limit is not None or offset) and not order_by:
        raise SourceSelectionError('Specify order_by for pagination. Include a unique tie breaker.')

    statement = select(*(source.c[key].label(key) for key in selected)).select_from(source)
    for key, value in (filters or {}).items():
        check_local(key)
        column = source.c[key]
        predicate = column.is_(None) if value is None else column == bindparam(None, value, type_=column.type)
        statement = statement.where(predicate)
    for item in order_by:
        key = item.removeprefix('-')
        check_local(key)
        column = source.c[key]
        statement = statement.order_by(column.desc() if item.startswith('-') else column.asc())
    if limit is not None:
        statement = statement.limit(limit)
    if offset:
        statement = statement.offset(offset)
    return statement


def _adapter[T](return_type: Any, row_type: type[T] | None) -> TypeAdapter[T] | None:
    if return_type is not None:
        if row_type is not None:
            raise TypeError('Pass only row_type, without the deprecated return_type.')
        warn(
            'Drop return_type for dictionaries or pass row_type=RawRow to validate rows.',
            DeprecationWarning,
            stacklevel=3,
        )
    return TypeAdapter(row_type) if row_type is not None else None


class SqlalchemyConverter:
    """Return dictionaries or validate each mapping against an explicit raw row type.

    For example, use ``execute_all(statement, row_type=TeamRaw)`` with a
    TypedDict containing the id columns consumed by Resolve. A legacy DTO
    argument continues to return dictionaries during migration.
    """

    def __init__(self, session: Session) -> None:
        self.session = session

    @overload
    def execute_all[T](self, statement: Select, *, row_type: type[T]) -> list[T]: ...

    @overload
    def execute_all(self, statement: Select, return_type: Any = None) -> list[Row]: ...

    def execute_all(self, statement: Select, return_type: Any = None, *, row_type: type | None = None) -> list[Any]:
        """Run the select and project the complete result."""
        adapter = _adapter(return_type, row_type)
        rows = self.session.execute(statement).mappings()
        if adapter is None:
            return [dict(row) for row in rows]
        return [adapter.validate_python(dict(row)) for row in rows]

    @overload
    def execute_one[T](self, statement: Select, *, row_type: type[T]) -> T | None: ...

    @overload
    def execute_one(self, statement: Select, return_type: Any = None) -> Row | None: ...

    def execute_one(self, statement: Select, return_type: Any = None, *, row_type: type | None = None) -> Any:
        """Return the first projected row or None when the select matched nothing."""
        adapter = _adapter(return_type, row_type)
        row = self.session.execute(statement).mappings().first()
        if row is None:
            return None
        return dict(row) if adapter is None else adapter.validate_python(dict(row))
