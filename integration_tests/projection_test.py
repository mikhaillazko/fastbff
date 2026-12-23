"""Views share declarations, but their provider scopes and caches are independent."""

import asyncio
from typing import Annotated
from typing import TypedDict

import pytest
from fastapi import Depends
from fastapi import FastAPI
from fastapi import Header
from fastapi.testclient import TestClient
from pydantic import BaseModel
from pydantic import Field
from pydantic import ValidationError

from fastbff import EntityQuery
from fastbff import Query
from fastbff import QueryExecutor
from fastbff import QueryExecutorMock
from fastbff import QueryNotRegisteredError
from fastbff import QueryRegistrationError
from fastbff import Resolve
from fastbff import ResolveError
from fastbff import SyncQueryExecutor
from fastbff import UnstubbedQueryError


class _User(BaseModel):
    id: int
    region: str


class _Users(EntityQuery[int, _User]):
    ids: frozenset[int]


class _Row(TypedDict):
    id: int
    owner_id: int
    reviewer_id: int
    internal: str


class _Rows(Query[list[_Row]]):
    offset: int = 0


class _Summary(BaseModel, extra='allow'):
    id: int


class _Detail(BaseModel, extra='forbid'):
    id: int
    owner: Annotated[_User, Resolve(_Users)] = Field(validation_alias='owner_id')
    reviewer: Annotated[_User, Resolve(_Users)] = Field(validation_alias='reviewer_id')


def test_routes_select_dependencies_per_view_and_preserve_fastapi_overrides(app):
    calls = []

    def region(x_region: Annotated[str, Header()]):
        return x_region

    @app.queries
    async def users(q: _Users, area: Annotated[str, Depends(region)]) -> dict[int, _User]:
        calls.append((area, q.ids))
        return {key: _User(id=key, region=area) for key in q.ids}

    @app.queries
    def rows(q: _Rows) -> list[_Row]:
        calls.append(q.offset)
        return [{'id': q.offset + 1, 'owner_id': 10, 'reviewer_id': 20, 'internal': 'hidden'}]

    summary = app.project(_Rows, into=_Summary)
    detail = app.project(_Rows, into=_Detail)
    assert app.project(_Rows, into=_Summary) is summary
    assert summary.provider is not detail.provider
    assert [q.query_type for q in summary.explain().queries] == [_Rows]
    assert detail.explain().dependents_of(_Users) == (_Rows,)
    assert detail.explain().queries[-1].columns == ('id', 'owner_id', 'reviewer_id')
    assert detail.explain().queries[-1].view is _Detail
    assert '_Detail' in str(detail.explain())
    assert app.explain(_Rows).queries[0].view is None

    api = FastAPI()

    @api.get('/summary')
    async def short(ex: Annotated[QueryExecutor, Depends(summary.provider)]) -> list[_Summary]:
        return await summary.fetch(ex, _Rows())

    @api.get('/detail')
    def full(ex: Annotated[SyncQueryExecutor, Depends(detail.sync_provider)]) -> list[_Detail]:
        first = detail.fetch_sync(ex, _Rows(offset=1))
        assert first is detail.fetch_sync(ex, _Rows(offset=1))
        return first

    paths = api.openapi()['paths']
    assert 'parameters' not in paths['/summary']['get']
    (parameter,) = paths['/detail']['get']['parameters']
    assert (parameter['name'], parameter['in']) == ('x-region', 'header')
    with TestClient(api) as client:
        assert client.get('/summary').json() == [{'id': 1}]
        assert client.get('/detail').status_code == 422
        assert calls == [0]
        assert client.get('/detail', headers={'x-region': 'east'}).json() == [
            {'id': 2, 'owner': {'id': 10, 'region': 'east'}, 'reviewer': {'id': 20, 'region': 'east'}}
        ]
        api.dependency_overrides[region] = lambda: 'west'
        assert client.get('/detail').json()[0]['owner']['region'] == 'west'
    assert calls == [0, 1, ('east', {10, 20}), 1, ('west', {10, 20})]


def test_existing_dto_handler_can_supply_an_independent_summary(app):
    class Full(Query[list[_Detail]]):
        pass

    @app.queries(Full)
    async def rows() -> list[_Row]:
        return [{'id': 3, 'owner_id': 11, 'reviewer_id': 21, 'internal': 'private'}]

    summary = app.project(Full, into=_Summary)
    assert asyncio.run(summary.fetch(summary.provider(), Full())) == [_Summary(id=3)]
    assert app.query_annotations[Full].output_type == list[_Detail]
    assert app.query_annotations[Full].view is None


def test_optional_rows_cache_only_valid_views_and_reject_wrong_scopes(app):
    class Find(Query[_Row | None]):
        index: int

    attempts = []

    @app.queries
    async def find(q: Find) -> _Row | None:
        attempts.append(q.index)
        if q.index == 0:
            return None
        return {'id': 'bad' if len(attempts) == 2 else q.index, 'owner_id': 1, 'reviewer_id': 2, 'internal': 'private'}

    class RawOwner(BaseModel):
        owner_id: int

    view = app.project(Find, into=_Summary)
    other = app.project(Find, into=RawOwner)

    async def run():
        ex = view.provider()
        assert await view.fetch(ex, Find(index=0)) is None
        assert await view.fetch(ex, Find(index=0)) is None
        with pytest.raises(ValidationError):
            await view.fetch(ex, Find(index=3))
        assert await view.fetch(ex, Find(index=3)) == _Summary(id=3)
        for call in (
            other.fetch(ex, Find(index=3)),
            ex.fetch(Find(index=3)),
            view.fetch(other.provider(), Find(index=3)),
        ):
            with pytest.raises(QueryNotRegisteredError, match='matching projection'):
                await call
        assert (await app.executor_for(Find)().fetch(Find(index=3)))['internal'] == 'private'

    asyncio.run(run())
    assert attempts == [0, 3, 3, 3]


def test_custom_resolver_has_its_dependencies_and_explicit_dynamic_roots(app):
    class Prefix(Query[str]):
        pass

    @app.queries(Prefix)
    async def prefix() -> str:
        return 'label'

    async def names(ids, ex: QueryExecutor, suffix: str = Depends(lambda: '!')):
        value = await ex.fetch(Prefix())
        return {key: f'{value}-{key}{suffix}' for key in ids}

    class Labels(BaseModel):
        id: Annotated[str, Resolve(resolver=names)]

    @app.queries(_Rows)
    async def rows() -> list[_Row]:
        return [{'id': 3, 'owner_id': 11, 'reviewer_id': 21, 'internal': 'private'}]

    view = app.project(_Rows, into=Labels, include=(Prefix,))
    api = FastAPI()

    @api.get('/')
    async def endpoint(ex: Annotated[QueryExecutor, Depends(view.provider)]) -> list[Labels]:
        return await view.fetch(ex, _Rows())

    with TestClient(api) as client:
        assert client.get('/').json() == [{'id': 'label-3!'}]


def test_invalid_projections_do_not_publish_a_provider(app):
    class Scalar(Query[int]):
        pass

    class Missing(BaseModel):
        missing: str

    @app.queries(Scalar)
    async def scalar() -> int:
        return 2

    @app.queries(_Rows)
    async def rows() -> list[_Row]:
        return [2]

    with pytest.raises(QueryRegistrationError, match='mapping'):
        app.project(Scalar, into=_Summary)
    with pytest.raises(QueryRegistrationError, match='object model'):
        app.project(_Rows, into=int)
    with pytest.raises(QueryRegistrationError, match='missing column'):
        app.project(_Rows, into=Missing)
    view = app.project(_Rows, into=_Summary)
    with pytest.raises(ResolveError, match='raw mapping'):
        asyncio.run(view.fetch(view.provider(), _Rows()))


def test_strict_mock_isolates_views_and_the_original_query(app):
    class Other(BaseModel):
        id: int

    @app.queries(_Rows)
    async def rows() -> list[_Row]:
        raise AssertionError

    view = app.project(_Rows, into=_Summary)
    other = app.project(_Rows, into=Other)
    mock = QueryExecutorMock(strict=True)
    mock.stub_query(_Rows, [])
    mock.stub_projection(view, [_Summary(id=42)])
    with pytest.raises(ValidationError):
        mock.stub_projection(view, _Summary(id=9))
    assert asyncio.run(view.fetch(mock, _Rows())) == [_Summary(id=42)]
    assert asyncio.run(mock.fetch(_Rows())) == []
    with pytest.raises(UnstubbedQueryError):
        asyncio.run(view.fetch(mock, _Users(ids={3})))
    with pytest.raises(UnstubbedQueryError, match='stub_projection'):
        asyncio.run(other.fetch(mock, _Rows()))
    mock.reset_mock()
    with pytest.raises(UnstubbedQueryError, match='stub_projection'):
        asyncio.run(view.fetch(mock, _Rows()))


def test_optional_page_and_single_untyped_row(app):
    class Maybe(Query[list[_Row] | None]):
        empty: bool

    class One(Query[dict[str, int]]):
        pass

    @app.queries
    async def maybe(q: Maybe) -> list[_Row] | None:
        return [] if q.empty else None

    @app.queries(One)
    async def one() -> dict[str, int]:
        return {'id': 42}

    async def run():
        view = app.project(Maybe, into=_Summary)
        ex = view.provider()
        assert await view.fetch(ex, Maybe(empty=False)) is None
        assert await view.fetch(ex, Maybe(empty=True)) == []
        single = app.project(One, into=_Summary)
        assert await single.fetch(single.provider(), One()) == _Summary(id=42)

    asyncio.run(run())
