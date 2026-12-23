"""Tests for ``QueryExecutorMock`` — stub/reset semantics.

Stubs short-circuit the real handler on both
direct ``await mock.fetch(...)`` calls and the render pipeline (``Resolve``).
"""

from dataclasses import dataclass
from typing import Annotated

import pytest
from pydantic import BaseModel

from fastbff import EntityQuery
from fastbff import Query
from fastbff import QueryExecutorMock
from fastbff import Resolve
from fastbff import UnstubbedQueryError


@dataclass(frozen=True)
class _PlainResult:
    value: str


class _UserDTO(BaseModel):
    id: int
    name: str = ''


class _FetchPlainQuery(Query[_PlainResult]):
    key: str


class _FetchUsers(EntityQuery[int, _UserDTO]):
    ids: frozenset[int]


@pytest.mark.anyio
async def test_mock_stub_query_returns_stub_without_calling_handler(app) -> None:
    """A stubbed query short-circuits ``fetch`` — the (async) handler never runs."""

    # Arrange
    calls = 0

    @app.queries
    async def fetch_plain(query: _FetchPlainQuery) -> _PlainResult:
        nonlocal calls
        calls += 1
        return _PlainResult(value=query.key)

    mock = QueryExecutorMock.create(query_annotations=app.query_annotations)
    stub = _PlainResult(value='stubbed')
    mock.stub_query(_FetchPlainQuery, stub)

    # Act
    result = await mock.fetch(_FetchPlainQuery(key='real'))

    # Assert
    assert result is stub
    assert calls == 0


@pytest.mark.anyio
async def test_mock_unstubbed_query_falls_through_to_real_handler(app) -> None:
    """An un-stubbed query reaches the real ``QueryExecutor.fetch``."""

    # Arrange
    @app.queries
    async def fetch_plain(query: _FetchPlainQuery) -> _PlainResult:
        return _PlainResult(value=query.key)

    mock = QueryExecutorMock.create(query_annotations=app.query_annotations)

    # Act
    result = await mock.fetch(_FetchPlainQuery(key='real'))

    # Assert
    assert result == _PlainResult(value='real')


@pytest.mark.anyio
async def test_mock_reset_clears_query_stubs(app) -> None:
    """``reset_mock`` drops the stub, so the next fetch hits the real handler."""

    # Arrange
    @app.queries
    async def fetch_plain(query: _FetchPlainQuery) -> _PlainResult:
        return _PlainResult(value=query.key)

    mock = QueryExecutorMock.create(query_annotations=app.query_annotations)
    mock.stub_query(_FetchPlainQuery, _PlainResult(value='stubbed'))

    # Act
    mock.reset_mock()

    result = await mock.fetch(_FetchPlainQuery(key='real'))

    # Assert
    assert result.value == 'real'


class _TeamDTO(BaseModel):
    id: int
    owner: Annotated[_UserDTO | None, Resolve(_FetchUsers)]


class _FetchTeams(Query[list[_TeamDTO]]):
    pass


@pytest.fixture()
def teams_mock(app):
    db_calls = []

    @app.queries
    async def fetch_users(query: _FetchUsers) -> dict[int, _UserDTO]:
        db_calls.append(query.ids)
        return {i: _UserDTO(id=i, name=f'db:u{i}') for i in query.ids}

    @app.queries(_FetchTeams)
    async def fetch_teams() -> list[dict[str, int]]:
        return [{'id': 1, 'owner': 10}, {'id': 2, 'owner': 20}]

    mock = QueryExecutorMock.create(query_annotations=app.query_annotations)
    mock.stub_query(
        _FetchUsers,
        {10: _UserDTO(id=10, name='stub:u10'), 20: _UserDTO(id=20, name='stub:u20')},
    )
    return mock, db_calls


@pytest.mark.anyio
async def test_mock_stubbed_entity_query_honoured_through_resolve(teams_mock) -> None:
    # Arrange
    mock, db_calls = teams_mock

    # Act
    results = await mock.fetch(_FetchTeams())

    # Assert
    assert [row.owner.name for row in results] == ['stub:u10', 'stub:u20']
    assert db_calls == []


@pytest.mark.anyio
async def test_replacing_entity_stub_invalidates_rendered_teams(teams_mock) -> None:
    # Arrange
    mock, db_calls = teams_mock
    await mock.fetch(_FetchTeams())

    # Act
    mock.stub_query(_FetchUsers, {10: _UserDTO(id=10, name='new')})
    results = await mock.fetch(_FetchTeams())

    # Assert
    assert results[0].owner.name == 'new'
    assert results[1].owner is None
    assert db_calls == []


@pytest.mark.anyio
async def test_reset_restores_the_real_entity_handler_for_rendered_teams(teams_mock) -> None:
    # Arrange
    mock, db_calls = teams_mock
    await mock.fetch(_FetchTeams())

    # Act
    mock.reset_mock()
    results = await mock.fetch(_FetchTeams())

    # Assert
    assert [row.owner.name for row in results] == ['db:u10', 'db:u20']
    assert db_calls == [{10, 20}]


@pytest.fixture(params=['standalone', 'registered'])
def strict_mock(app, request):
    @app.queries
    async def fetch_plain(query: _FetchPlainQuery) -> _PlainResult:
        pytest.fail('A strict mock must never dispatch the real handler')

    if request.param == 'standalone':
        return QueryExecutorMock(strict=True)
    return QueryExecutorMock.create(app.query_annotations, strict=True)


@pytest.mark.anyio
async def test_strict_mock_rejects_unstubbed_queries_without_exposing_inputs(strict_mock):
    # Arrange
    query = _FetchPlainQuery(key='private')

    # Act
    with pytest.raises(UnstubbedQueryError) as exc:
        await strict_mock.fetch(query)

    # Assert
    exc.match('_FetchPlainQuery')
    assert query.key not in str(exc.value)


@pytest.mark.anyio
async def test_strict_mock_never_falls_through_after_reset(strict_mock):
    # Arrange
    query = _FetchPlainQuery(key='private')
    strict_mock.stub_query(_FetchPlainQuery, _PlainResult('stub'))
    before_reset = await strict_mock.fetch(query)

    # Act
    strict_mock.reset_mock()
    with pytest.raises(UnstubbedQueryError):
        await strict_mock.fetch(query)

    # Assert
    assert before_reset == _PlainResult('stub')


@pytest.mark.anyio
async def test_reset_drops_entity_absences_and_cached_rows(app):
    # Arrange
    rows = {10: _UserDTO(id=10)}

    @app.queries
    async def users(query: _FetchUsers) -> dict[int, _UserDTO]:
        return {key: rows[key] for key in query.ids if key in rows}

    mock = QueryExecutorMock.create(app.query_annotations, strict=False)
    query = _FetchUsers(ids={10, 20})
    before_reset = await mock.fetch(query)
    rows.clear()
    rows[20] = _UserDTO(id=20)

    # Act
    mock.reset_mock()
    after_reset = await mock.fetch(query)

    # Assert
    assert set(before_reset) == {10}
    assert set(after_reset) == {20}
