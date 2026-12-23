"""Unit tests for :class:`SqlalchemyConverter`.

Spins up an in-memory SQLite to exercise the SQL → row mapping path
without involving the rest of fastbff. The integration test under
``integration_tests/`` covers the converter wired through a real
``@queries`` handler + ``Resolve`` field composition.
"""

from collections.abc import Iterator
from typing import TypedDict

import pytest
from pydantic import BaseModel
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy import select
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.orm import Mapped
from sqlalchemy.orm import Session
from sqlalchemy.orm import mapped_column

from fastbff.sqlalchemy import SqlalchemyConverter


class _Base(DeclarativeBase):
    pass


class _ItemRow(_Base):
    __tablename__ = 'items'
    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str]


class _ItemDTO(BaseModel):
    id: int
    label: str


@pytest.fixture()
def converter(request: pytest.FixtureRequest) -> Iterator[SqlalchemyConverter]:
    engine = create_engine('sqlite:///:memory:', future=True)
    request.addfinalizer(engine.dispose)
    _Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        session.add_all([_ItemRow(id=1, label='a'), _ItemRow(id=2, label='b')])
        session.commit()
        yield SqlalchemyConverter(session)


def test_execute_all_returns_rows_keyed_by_field_name(converter: SqlalchemyConverter) -> None:
    rows = converter.execute_all(select(_ItemRow.id, _ItemRow.label))

    assert rows == [{'id': 1, 'label': 'a'}, {'id': 2, 'label': 'b'}]


def test_execute_one_returns_first_row_or_none(converter: SqlalchemyConverter) -> None:
    first = converter.execute_one(select(_ItemRow.id, _ItemRow.label).where(_ItemRow.id == 1))
    missing = converter.execute_one(select(_ItemRow.id, _ItemRow.label).where(_ItemRow.id == 999))

    assert first == {'id': 1, 'label': 'a'}
    assert missing is None


def test_label_renames_column_to_match_field_name(converter: SqlalchemyConverter) -> None:
    statement = select(_ItemRow.id, _ItemRow.label.label('renamed'))
    rows = converter.execute_all(statement)

    assert rows == [{'id': 1, 'renamed': 'a'}, {'id': 2, 'renamed': 'b'}]


def test_row_type_validates_mappings_and_distinguishes_empty_results(converter: SqlalchemyConverter):
    class Raw(TypedDict):
        id: int
        label: str

    statement = select(_ItemRow.id, _ItemRow.label)
    assert converter.execute_all(statement, row_type=Raw) == [{'id': 1, 'label': 'a'}, {'id': 2, 'label': 'b'}]
    assert converter.execute_one(statement, row_type=_ItemDTO) == _ItemDTO(id=1, label='a')
    assert converter.execute_one(statement.where(_ItemRow.id == 0), row_type=Raw) is None
    with pytest.raises(ValidationError, match='label'):
        converter.execute_all(select(_ItemRow.id), row_type=Raw)


def test_legacy_output_types_still_return_dictionaries(converter: SqlalchemyConverter):
    statement = select(_ItemRow.id, _ItemRow.label)
    with pytest.warns(DeprecationWarning, match='return_type'):
        assert converter.execute_all(statement, list[_ItemDTO])[0] == {'id': 1, 'label': 'a'}
    with pytest.warns(DeprecationWarning, match='return_type'):
        assert converter.execute_one(statement, return_type=_ItemDTO) == {'id': 1, 'label': 'a'}
    with pytest.raises(TypeError, match='only row_type'):
        converter.execute_one(statement, _ItemDTO, row_type=_ItemDTO)
