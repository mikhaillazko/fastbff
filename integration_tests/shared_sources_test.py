"""Shared source columns are read from the original row, before any merged value."""

from typing import Annotated
from typing import NewType
from typing import TypedDict

import pytest
from pydantic import BaseModel
from pydantic import Field
from sqlalchemy import column
from sqlalchemy import table

from fastbff import EntityQuery
from fastbff import Query
from fastbff import QueryRegistrationError
from fastbff import Resolve
from fastbff import ResolveRegistrationError
from fastbff import SourceSelection
from fastbff.sqlalchemy import select_page

ProfileId = NewType('ProfileId', int)
OtherId = NewType('OtherId', int)


class _Labels(EntityQuery[ProfileId, str]):
    ids: frozenset[ProfileId]


class _Members(EntityQuery[ProfileId, list[str]]):
    ids: frozenset[ProfileId]


class _Row(TypedDict):
    id: ProfileId
    other_id: OtherId


class _Read(Query[list[_Row]]):
    pass


class _Detail(BaseModel, extra='forbid'):
    id: ProfileId
    members: Annotated[list[str], Resolve(_Members, source='id')]
    label: Annotated[str, Resolve(_Labels, source='id')] = Field(alias='displayName')


@pytest.fixture()
def sources(app):
    selections = []
    calls = []

    @app.queries
    async def labels(q: _Labels) -> dict[ProfileId, str]:
        calls.append(q.ids)
        return {key: f'profile {key}' for key in q.ids}

    @app.queries
    async def members(q: _Members) -> dict[ProfileId, list[str]]:
        return {key: ['Sam', 'Lee'] for key in q.ids}

    @app.queries(_Read)
    async def rows(selection: SourceSelection) -> list[_Row]:
        selections.append(selection)
        return [{'id': 8, 'other_id': 9}]

    return selections, calls


@pytest.mark.anyio
async def test_two_relations_and_local_id_select_one_column(app, sources):
    # Arrange
    selections, calls = sources
    view = app.project(_Read, into=_Detail)

    # Act
    (detail,) = await view.fetch(view.provider(), _Read())
    payload = detail.model_dump(by_alias=True)
    fields = view.explain().queries[-1].fields

    # Assert
    assert payload == {'id': 8, 'members': ['Sam', 'Lee'], 'displayName': 'profile 8'}
    assert selections == [SourceSelection(('id',), frozenset({'members', 'label', 'displayName'}))]
    assert calls == [{8}]
    assert [field.source for field in fields] == ['id', 'id']


@pytest.mark.anyio
async def test_sql_projection_can_filter_and_sort_the_shared_raw_key(app, sources):
    # Arrange
    selections, _ = sources
    view = app.project(_Read, into=_Detail)
    await view.fetch(view.provider(), _Read())
    profiles = table('profiles', column('id'), column('other_id'))

    # Act
    statement = select_page(profiles, selections[0], columns=('id', 'other_id'), filters={'id': 8}, order_by=('id',))

    # Assert
    assert tuple(statement.selected_columns.keys()) == ('id',)
    assert 'ORDER BY profiles.id' in str(statement)


@pytest.mark.anyio
@pytest.mark.parametrize('extra', ['allow', 'forbid'])
async def test_lookup_only_input_is_private_even_with_a_serialization_alias(app, sources, extra):
    # Arrange
    class _View(BaseModel, extra=extra):
        name: Annotated[str, Resolve(_Labels, source='id')] = Field(serialization_alias='label')
        duplicate: Annotated[str, Resolve(_Labels, source='id')]

    view = app.project(_Read, into=_View)
    _, calls = sources

    # Act
    (item,) = await view.fetch(view.provider(), _Read())
    payload = item.model_dump(by_alias=True)

    # Assert
    assert payload == {'label': 'profile 8', 'duplicate': 'profile 8'}
    assert calls == [{8}]


@pytest.mark.anyio
async def test_shared_iterator_replays_the_same_keys_for_each_consumer(app, sources):
    # Arrange
    async def load_tags(ids: frozenset[int]) -> dict[int, str]:
        return {key: f'tag {key}' for key in ids}

    class _View(BaseModel):
        ids: list[int]
        names: Annotated[list[str], Resolve(_Labels, source='ids')]
        tags: Annotated[list[str], Resolve(resolver=load_tags, source='ids')]

    class _Get(Query[_View]):
        pass

    @app.queries(_Get)
    async def get() -> dict:
        return {'ids': iter([8, 3, 8])}

    # Act
    item = await app.executor_for(_Get)().fetch(_Get())

    # Assert
    assert item.ids == [8, 3, 8]
    assert item.names == ['profile 8', 'profile 3', 'profile 8']
    assert item.tags == ['tag 8', 'tag 3', 'tag 8']


@pytest.mark.anyio
async def test_defaults_use_original_presence_even_when_a_sibling_writes_the_source(app, sources):
    # Arrange
    class _View(BaseModel, extra='forbid'):
        first: Annotated[str, Resolve(_Labels, source='id')]
        second: Annotated[str, Resolve(_Labels, source='first')] = 'omitted'

    class _Get(Query[list[_View]]):
        pass

    raw = {'id': 5, 'second': 'untrusted'}
    ready = _View(first='already validated')

    @app.queries(_Get)
    async def get() -> list[dict]:
        return [ready, raw, {'id': 7, 'first': 8}]

    # Act
    result = await app.executor_for(_Get)().fetch(_Get())

    # Assert
    assert result[0] is ready
    assert (result[1].first, result[1].second) == ('profile 5', 'omitted')
    assert (result[2].first, result[2].second) == ('profile 7', 'profile 8')
    assert raw == {'id': 5, 'second': 'untrusted'}


@pytest.mark.parametrize('source', ['', 0, ('id',)])
def test_resolve_requires_a_nonempty_source_column(source):
    # Arrange
    expected = 'nonempty column'

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        Resolve(_Labels, source=source)

    # Assert
    exc_info.match(expected)


@pytest.mark.parametrize(
    ('source', 'error', 'message'),
    [
        ('other_id', ResolveRegistrationError, 'OtherId.*ProfileId'),
        ('unknown', QueryRegistrationError, 'missing column'),
    ],
)
def test_projection_checks_explicit_source_column(app, sources, source, error, message):
    # Arrange
    class _View(BaseModel):
        label: Annotated[str, Resolve(_Labels, source=source)]

    # Act
    with pytest.raises(error) as exc_info:
        app.project(_Read, into=_View)

    # Assert
    exc_info.match(message)
    assert sources == ([], [])


def test_same_validation_destination_is_still_ambiguous(app, sources):
    # Arrange
    class _Bad(BaseModel):
        id: ProfileId
        label: Annotated[str, Resolve(_Labels, source='id')] = Field(validation_alias='id')

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        app.project(_Read, into=_Bad)

    # Assert
    exc_info.match(r'_Bad.id.*_Bad.label.*distinct')
