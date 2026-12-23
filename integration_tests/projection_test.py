"""Views share declarations, but their provider scopes and caches are independent."""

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


def _region(x_region: Annotated[str, Header()]):
    return x_region


@pytest.fixture()
def backend_calls():
    return []


@pytest.fixture()
def team_views(app, backend_calls):
    @app.queries
    async def users(q: _Users, area: Annotated[str, Depends(_region)]) -> dict[int, _User]:
        backend_calls.append((area, q.ids))
        return {key: _User(id=key, region=area) for key in q.ids}

    @app.queries
    def rows(q: _Rows) -> list[_Row]:
        backend_calls.append(q.offset)
        return [{'id': q.offset + 1, 'owner_id': 10, 'reviewer_id': 20, 'internal': 'hidden'}]

    summary = app.project(_Rows, into=_Summary)
    detail = app.project(_Rows, into=_Detail)
    return summary, detail


def test_projection_provider_is_cached_per_view(app, team_views):
    # Arrange
    summary, detail = team_views

    # Act
    repeated = app.project(_Rows, into=_Summary)

    # Assert
    assert repeated is summary
    assert summary.provider is not detail.provider


def test_projection_plans_select_dependencies_per_view(app, team_views):
    # Arrange
    summary, detail = team_views

    # Act
    summary_plan = summary.explain()
    detail_plan = detail.explain()
    raw_plan = app.explain(_Rows)

    # Assert
    assert [q.query_type for q in summary_plan.queries] == [_Rows]
    assert detail_plan.dependents_of(_Users) == (_Rows,)
    assert detail_plan.queries[-1].columns == ('id', 'owner_id', 'reviewer_id')
    assert detail_plan.queries[-1].view is _Detail
    assert '_Detail' in str(detail_plan)
    assert raw_plan.queries[0].view is None


@pytest.fixture()
def team_routes(team_views):
    summary, detail = team_views
    api = FastAPI()
    cache_hits = []

    @api.get('/summary')
    async def short(ex: Annotated[QueryExecutor, Depends(summary.provider)]) -> list[_Summary]:
        return await summary.fetch(ex, _Rows())

    @api.get('/detail')
    def full(ex: Annotated[SyncQueryExecutor, Depends(detail.sync_provider)]) -> list[_Detail]:
        first = detail.fetch_sync(ex, _Rows(offset=1))
        cache_hits.append(first is detail.fetch_sync(ex, _Rows(offset=1)))
        return first

    return api, cache_hits


def test_routes_document_only_the_headers_each_view_requires(team_routes):
    # Arrange
    api, _ = team_routes

    # Act
    paths = api.openapi()['paths']

    # Assert
    assert 'parameters' not in paths['/summary']['get']
    (parameter,) = paths['/detail']['get']['parameters']
    assert (parameter['name'], parameter['in']) == ('x-region', 'header')


def test_only_the_summary_route_runs_without_a_region(team_routes, backend_calls):
    # Arrange
    api, _ = team_routes

    # Act
    with TestClient(api) as client:
        summary = client.get('/summary')
        detail = client.get('/detail')

    # Assert
    assert summary.json() == [{'id': 1}]
    assert detail.status_code == 422
    assert backend_calls == [0]


def test_detail_route_honors_fastapi_overrides_with_a_fresh_cache_per_request(team_routes, backend_calls):
    # Arrange
    api, cache_hits = team_routes

    # Act
    with TestClient(api) as client:
        original = client.get('/detail', headers={'x-region': 'east'})
        api.dependency_overrides[_region] = lambda: 'west'
        overridden = client.get('/detail')

    # Assert
    assert original.json() == [
        {'id': 2, 'owner': {'id': 10, 'region': 'east'}, 'reviewer': {'id': 20, 'region': 'east'}}
    ]
    assert overridden.json()[0]['owner']['region'] == 'west'
    assert cache_hits == [True, True]
    assert backend_calls == [1, ('east', {10, 20}), 1, ('west', {10, 20})]


@pytest.mark.anyio
async def test_existing_dto_handler_can_supply_an_independent_summary(app):
    # Arrange
    class Full(Query[list[_Detail]]):
        pass

    @app.queries(Full)
    async def rows() -> list[_Row]:
        return [{'id': 3, 'owner_id': 11, 'reviewer_id': 21, 'internal': 'private'}]

    summary = app.project(Full, into=_Summary)
    executor = summary.provider()

    # Act
    result = await summary.fetch(executor, Full())

    # Assert
    assert result == [_Summary(id=3)]
    assert app.query_annotations[Full].output_type == list[_Detail]
    assert app.query_annotations[Full].view is None


class _Find(Query[_Row | None]):
    index: int


def _register_find(app, *responses):
    attempts = []
    results = iter(responses)

    @app.queries
    async def find(q: _Find) -> _Row | None:
        attempts.append(q.index)
        return next(results)

    return attempts


@pytest.fixture()
def team_row() -> _Row:
    return {'id': 3, 'owner_id': 1, 'reviewer_id': 2, 'internal': 'private'}


@pytest.mark.anyio
async def test_optional_projection_caches_an_absent_row(app):
    # Arrange
    attempts = _register_find(app, None, None)
    view = app.project(_Find, into=_Summary)
    executor = view.provider()
    missing = _Find(index=0)

    # Act
    first = await view.fetch(executor, missing)
    cached = await view.fetch(executor, missing)

    # Assert
    assert first is cached is None
    assert attempts == [0]


@pytest.mark.anyio
async def test_optional_projection_retries_after_validation_failure(app, team_row):
    # Arrange
    attempts = _register_find(app, {**team_row, 'id': 'bad'}, team_row)
    view = app.project(_Find, into=_Summary)
    executor = view.provider()
    query = _Find(index=3)

    # Act
    with pytest.raises(ValidationError):
        await view.fetch(executor, query)
    retry = await view.fetch(executor, query)

    # Assert
    assert retry == _Summary(id=3)
    assert attempts == [3, 3]


@pytest.mark.anyio
async def test_raw_executor_keeps_private_data_outside_the_cached_projection(app, team_row):
    # Arrange
    attempts = _register_find(app, team_row, team_row)
    view = app.project(_Find, into=_Summary)
    raw_executor = app.executor_for(_Find)()
    query = _Find(index=3)

    # Act
    projected = await view.fetch(view.provider(), query)
    raw = await raw_executor.fetch(query)

    # Assert
    assert projected == _Summary(id=3)
    assert raw['internal'] == 'private'
    assert attempts == [3, 3]


@pytest.mark.parametrize('mismatch', ['other-view', 'raw-query', 'other-provider'])
@pytest.mark.anyio
async def test_wrong_scope_cannot_access_a_cached_projection(app, team_row, mismatch):
    # Arrange
    class _RawOwner(BaseModel):
        owner_id: int

    attempts = _register_find(app, team_row)
    view = app.project(_Find, into=_Summary)
    other = app.project(_Find, into=_RawOwner)
    executor = view.provider()
    query = _Find(index=3)
    await view.fetch(executor, query)
    fetch = {
        'other-view': lambda: other.fetch(executor, query),
        'raw-query': lambda: executor.fetch(query),
        'other-provider': lambda: view.fetch(other.provider(), query),
    }[mismatch]

    # Act
    with pytest.raises(QueryNotRegisteredError) as exc_info:
        await fetch()

    # Assert
    exc_info.match('matching projection')
    assert attempts == [3]


def test_custom_resolver_has_its_dependencies_and_explicit_dynamic_roots(app):
    # Arrange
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

    # Act
    with TestClient(api) as client:
        response = client.get('/')

    # Assert
    assert response.status_code == 200
    assert response.json() == [{'id': 'label-3!'}]


class _Scalar(Query[int]):
    pass


class _Missing(BaseModel):
    missing: str


@pytest.mark.parametrize(
    ('source', 'target', 'message'),
    [
        (_Scalar, _Summary, 'mapping'),
        (_Rows, int, 'object model'),
        (_Rows, _Missing, 'missing column'),
    ],
)
def test_invalid_projections_do_not_publish_a_provider(app, source, target, message):
    # Arrange
    @app.queries(_Scalar)
    async def scalar() -> int:
        return 2

    @app.queries(_Rows)
    async def rows() -> list[_Row]:
        return []

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.project(source, into=target)
    valid_plan = app.project(_Rows, into=_Summary).explain()

    # Assert
    exc_info.match(message)
    assert valid_plan.roots == (_Rows,)


@pytest.mark.anyio
async def test_projected_fetch_rejects_non_mapping_rows(app):
    # Arrange
    @app.queries(_Rows)
    async def rows() -> list[_Row]:
        return [2]

    view = app.project(_Rows, into=_Summary)
    executor = view.provider()

    # Act
    with pytest.raises(ResolveError) as exc_info:
        await view.fetch(executor, _Rows())

    # Assert
    exc_info.match('raw mapping')


@pytest.fixture()
def stubbed_projection(app):
    @app.queries(_Rows)
    async def rows() -> list[_Row]:
        raise AssertionError

    view = app.project(_Rows, into=_Summary)
    mock = QueryExecutorMock(strict=True)
    mock.stub_query(_Rows, [])
    mock.stub_projection(view, [_Summary(id=42)])
    return mock, view


@pytest.mark.anyio
async def test_invalid_stub_leaves_the_previous_projection_stub_intact(stubbed_projection):
    # Arrange
    mock, view = stubbed_projection

    # Act
    with pytest.raises(ValidationError):
        mock.stub_projection(view, _Summary(id=9))
    result = await view.fetch(mock, _Rows())

    # Assert
    assert result == [_Summary(id=42)]


@pytest.mark.anyio
async def test_strict_mock_isolates_the_projection_and_the_original_query(stubbed_projection):
    # Arrange
    mock, view = stubbed_projection

    # Act
    projected = await view.fetch(mock, _Rows())
    raw = await mock.fetch(_Rows())

    # Assert
    assert projected == [_Summary(id=42)]
    assert raw == []


@pytest.mark.anyio
async def test_projection_stub_rejects_a_different_source(stubbed_projection):
    # Arrange
    mock, view = stubbed_projection
    query = _Users(ids={3})

    # Act
    with pytest.raises(UnstubbedQueryError) as exc_info:
        await view.fetch(mock, query)

    # Assert
    assert 'stub_projection' in str(exc_info.value)


@pytest.mark.anyio
async def test_projection_stub_does_not_apply_to_another_view(app, stubbed_projection):
    # Arrange
    class _Other(BaseModel):
        id: int

    mock, _ = stubbed_projection
    other = app.project(_Rows, into=_Other)

    # Act
    with pytest.raises(UnstubbedQueryError) as exc_info:
        await other.fetch(mock, _Rows())

    # Assert
    exc_info.match('stub_projection')


@pytest.mark.anyio
async def test_reset_removes_projection_stubs(stubbed_projection):
    # Arrange
    mock, view = stubbed_projection
    await view.fetch(mock, _Rows())

    # Act
    mock.reset_mock()
    with pytest.raises(UnstubbedQueryError) as exc_info:
        await view.fetch(mock, _Rows())

    # Assert
    exc_info.match('stub_projection')


@pytest.mark.parametrize(('empty', 'expected'), [(False, None), (True, [])])
@pytest.mark.anyio
async def test_optional_page_distinguishes_empty_from_absent(app, empty, expected):
    # Arrange
    class _Maybe(Query[list[_Row] | None]):
        empty: bool

    @app.queries
    async def maybe(q: _Maybe) -> list[_Row] | None:
        return [] if q.empty else None

    view = app.project(_Maybe, into=_Summary)
    executor = view.provider()

    # Act
    result = await view.fetch(executor, _Maybe(empty=empty))

    # Assert
    assert result == expected


@pytest.mark.anyio
async def test_project_single_untyped_row(app):
    # Arrange
    class _One(Query[dict[str, int]]):
        pass

    @app.queries(_One)
    async def one() -> dict[str, int]:
        return {'id': 42}

    view = app.project(_One, into=_Summary)
    executor = view.provider()

    # Act
    result = await view.fetch(executor, _One())

    # Assert
    assert result == _Summary(id=42)
