"""SQLAlchemy row projection. The executor owns final DTO validation."""

from typing import Any
from typing import overload
from warnings import warn

from pydantic import TypeAdapter
from sqlalchemy import Select
from sqlalchemy.orm import Session

type Row = dict[str, Any]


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
    def execute_all[T](self, statement: Select[Any], *, row_type: type[T]) -> list[T]: ...

    @overload
    def execute_all(self, statement: Select[Any], return_type: Any = None) -> list[Row]: ...

    def execute_all(
        self, statement: Select[Any], return_type: Any = None, *, row_type: type | None = None
    ) -> list[Any]:
        """Run the select and project the complete result."""
        adapter = _adapter(return_type, row_type)
        rows = self.session.execute(statement).mappings()
        if adapter is None:
            return [dict(row) for row in rows]
        return [adapter.validate_python(dict(row)) for row in rows]

    @overload
    def execute_one[T](self, statement: Select[Any], *, row_type: type[T]) -> T | None: ...

    @overload
    def execute_one(self, statement: Select[Any], return_type: Any = None) -> Row | None: ...

    def execute_one(self, statement: Select[Any], return_type: Any = None, *, row_type: type | None = None) -> Any:
        """Return the first projected row or None when the select matched nothing."""
        adapter = _adapter(return_type, row_type)
        row = self.session.execute(statement).mappings().first()
        if row is None:
            return None
        return dict(row) if adapter is None else adapter.validate_python(dict(row))
