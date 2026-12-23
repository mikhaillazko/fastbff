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
from sqlalchemy import literal
from sqlalchemy import select
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.orm import Mapped
from sqlalchemy.orm import Session
from sqlalchemy.orm import mapped_column

from fastbff import SourceSelection
from fastbff import SourceSelectionError
from fastbff.sqlalchemy import SqlalchemyConverter
from fastbff.sqlalchemy import select_page


class _Base(DeclarativeBase):
    pass


class _ItemRow(_Base):
    __tablename__ = 'items'
    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str]


class _ItemDTO(BaseModel):
    id: int
    label: str


class _RawItem(TypedDict):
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
    # Arrange
    statement = select(_ItemRow.id, _ItemRow.label)

    # Act
    rows = converter.execute_all(statement)

    # Assert
    assert rows == [{'id': 1, 'label': 'a'}, {'id': 2, 'label': 'b'}]


@pytest.mark.parametrize(('item_id', 'expected'), [(1, {'id': 1, 'label': 'a'}), (999, None)])
def test_execute_one_returns_first_row_or_none(converter: SqlalchemyConverter, item_id, expected) -> None:
    # Arrange
    statement = select(_ItemRow.id, _ItemRow.label).where(_ItemRow.id == item_id)

    # Act
    row = converter.execute_one(statement)

    # Assert
    assert row == expected


def test_label_renames_column_to_match_field_name(converter: SqlalchemyConverter) -> None:
    # Arrange
    statement = select(_ItemRow.id, _ItemRow.label.label('renamed'))

    # Act
    rows = converter.execute_all(statement)

    # Assert
    assert rows == [{'id': 1, 'renamed': 'a'}, {'id': 2, 'renamed': 'b'}]


def test_execute_all_validates_typed_mappings(converter: SqlalchemyConverter):
    # Arrange
    statement = select(_ItemRow.id, _ItemRow.label)

    # Act
    rows = converter.execute_all(statement, row_type=_RawItem)

    # Assert
    assert rows == [{'id': 1, 'label': 'a'}, {'id': 2, 'label': 'b'}]


def test_execute_one_converts_the_first_row_to_a_model(converter: SqlalchemyConverter):
    # Arrange
    statement = select(_ItemRow.id, _ItemRow.label)

    # Act
    row = converter.execute_one(statement, row_type=_ItemDTO)

    # Assert
    assert row == _ItemDTO(id=1, label='a')


def test_typed_execute_one_returns_none_for_an_empty_result(converter: SqlalchemyConverter):
    # Arrange
    statement = select(_ItemRow.id, _ItemRow.label).where(_ItemRow.id == 0)

    # Act
    row = converter.execute_one(statement, row_type=_RawItem)

    # Assert
    assert row is None


def test_typed_execute_all_rejects_missing_columns(converter: SqlalchemyConverter):
    # Arrange
    statement = select(_ItemRow.id)

    # Act
    with pytest.raises(ValidationError) as exc_info:
        converter.execute_all(statement, row_type=_RawItem)

    # Assert
    exc_info.match('label')


def test_legacy_execute_all_returns_dictionaries_with_a_warning(converter: SqlalchemyConverter):
    # Arrange
    statement = select(_ItemRow.id, _ItemRow.label)

    # Act
    with pytest.warns(DeprecationWarning, match='return_type'):
        rows = converter.execute_all(statement, list[_ItemDTO])

    # Assert
    assert rows[0] == {'id': 1, 'label': 'a'}


def test_legacy_execute_one_returns_a_dictionary_with_a_warning(converter: SqlalchemyConverter):
    # Arrange
    statement = select(_ItemRow.id, _ItemRow.label)

    # Act
    with pytest.warns(DeprecationWarning, match='return_type'):
        row = converter.execute_one(statement, return_type=_ItemDTO)

    # Assert
    assert row == {'id': 1, 'label': 'a'}


def test_row_type_cannot_be_combined_with_legacy_output_type(converter: SqlalchemyConverter):
    # Arrange
    statement = select(_ItemRow.id, _ItemRow.label)

    # Act
    with pytest.raises(TypeError) as exc_info:
        converter.execute_one(statement, _ItemDTO, row_type=_ItemDTO)

    # Assert
    exc_info.match('only row_type')


@pytest.fixture()
def scoped_items():
    return select(_ItemRow.id, _ItemRow.label, literal(None).label('optional')).where(_ItemRow.id != 1).subquery()


def test_page_null_filter_preserves_a_scoped_subquery(converter, scoped_items):
    # Arrange
    selection = SourceSelection(('id',))
    columns = ('id', 'label', 'optional')

    # Act
    statement = select_page(scoped_items, selection, columns=columns, filters={'optional': None})
    rows = converter.execute_all(statement)

    # Assert
    assert rows == [{'id': 2}]


def test_page_equality_uses_bound_values(converter, scoped_items):
    # Arrange
    selection = SourceSelection(('id',))
    columns = ('id', 'label', 'optional')
    text = "a' OR 1 = 1"

    # Act
    statement = select_page(scoped_items, selection, columns=columns, filters={'label': text})
    rows = converter.execute_all(statement)

    # Assert
    assert text not in str(statement)
    assert text in statement.compile().params.values()
    assert rows == []


def test_page_zero_limit_returns_no_rows(converter, scoped_items):
    # Arrange
    selection = SourceSelection(('id',))
    columns = ('id', 'label', 'optional')

    # Act
    statement = select_page(scoped_items, selection, columns=columns, order_by=('id',), limit=0)
    rows = converter.execute_all(statement)

    # Assert
    assert rows == []


@pytest.mark.parametrize(
    ('options', 'error'),
    [
        ({'filters': {'label': 'a'}}, 'local source column'),
        ({'order_by': ('-label',), 'limit': 1}, 'local source column'),
        ({'order_by': ('label.name',), 'limit': 1}, 'local source column'),
        ({'order_by': ('id DESC',)}, 'local source column'),
        ({'filters': {'unknown': 1}}, 'local source column'),
        ({'columns': ('id',)}, "Required source column 'label'"),
        ({'columns': ('id', 'absent')}, 'Unknown source column'),
        ({'columns': ('id', 'id')}, 'unique'),
        ({'columns': ()}, 'nonempty'),
        ({'order_by': 'id'}, 'tuple'),
        ({'limit': 1}, 'order_by'),
        ({'offset': 1}, 'order_by'),
        ({'offset': -1}, 'nonnegative'),
        ({'limit': -1}, 'nonnegative'),
        ({'limit': True}, 'nonnegative'),
    ],
)
def test_page_rejects_invalid_or_post_resolution_operations_before_sql(options, error):
    # Arrange
    # A raw key can have the same name as a resolved field. Its order may
    # differ from the final values, so ordering by that name is ambiguous.
    selection = SourceSelection(('id', 'label'), frozenset({'label'}))
    arguments = {'columns': ('id', 'label')} | options

    # Act
    with pytest.raises(SourceSelectionError) as exc_info:
        select_page(_ItemRow.__table__, selection, **arguments)

    # Assert
    exc_info.match(error)


def test_page_needs_an_explicit_from_clause():
    # Arrange
    source = select(_ItemRow.id)
    selection = SourceSelection()

    # Act
    with pytest.raises(SourceSelectionError) as exc_info:
        select_page(source, selection, columns=('id',))

    # Assert
    exc_info.match('subquery')


def test_page_needs_at_least_one_column():
    # Arrange
    selection = SourceSelection(())

    # Act
    with pytest.raises(SourceSelectionError) as exc_info:
        select_page(_ItemRow.__table__, selection, columns=('id',))

    # Assert
    exc_info.match('at least one')
