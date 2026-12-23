"""Integration contracts for directly declared route dependencies."""

from typing import Annotated

import pytest
from fastapi import Depends
from fastapi import FastAPI
from fastapi import Header
from fastapi import Security
from fastapi.security import OAuth2PasswordBearer
from fastapi.testclient import TestClient
from pydantic import BaseModel

from fastbff import EntityQuery
from fastbff import Query
from fastbff import QueryExecutor
from fastbff import QueryExecutorMock
from fastbff import QueryNotRegisteredError
from fastbff import QueryRegistrationError
from fastbff import Resolve
from fastbff import ResolveRegistrationError
from fastbff import SyncQueryExecutor


class _Public(Query[int]):
    pass


class _Private(Query[str]):
    pass


@pytest.fixture()
def regional_routes(app):
    events = []
    api = FastAPI()

    def region(x_region: Annotated[str, Header()]):
        events.append(x_region)
        return x_region

    @app.queries(_Public)
    async def public() -> int:
        return 42

    @app.queries(_Private)
    async def other(x: Annotated[str, Depends(region)]) -> str:
        return x

    @api.get('/')
    async def index(ex: Annotated[QueryExecutor, Depends(app.executor_for(_Public))]):
        return await ex.fetch(_Public())

    @api.get('/other')
    def private(ex: Annotated[SyncQueryExecutor, Depends(app.sync_executor_for(_Private))]):
        return ex.fetch(_Private())

    # Mixing class overrides and scoped providers must preserve both contracts.
    app.mount(api)
    return api, events


@pytest.mark.parametrize('headers', [{}, {'x-region': 'a'}])
def test_public_route_skips_unrelated_dependencies(regional_routes, headers):
    api, events = regional_routes

    with TestClient(api) as client:
        response = client.get('/', headers=headers)

    assert response.status_code == 200
    assert response.json() == 42
    assert events == []


def test_private_route_rejects_a_missing_region(regional_routes):
    api, events = regional_routes

    with TestClient(api) as client:
        response = client.get('/other')

    assert response.status_code == 422
    assert events == []


def test_private_route_receives_the_supplied_region(regional_routes):
    api, events = regional_routes

    with TestClient(api) as client:
        response = client.get('/other', headers={'x-region': 'b'})

    assert response.status_code == 200
    assert response.json() == 'b'
    assert events == ['b']


def test_openapi_only_documents_the_region_header_on_the_private_route(regional_routes):
    api, _ = regional_routes

    paths = api.openapi()['paths']

    assert 'parameters' not in paths['/']['get']
    (param,) = paths['/other']['get']['parameters']
    assert (param['name'], param['in'], param['required']) == ('x-region', 'header', True)


@pytest.fixture()
def search_api(app):
    class Body(BaseModel):
        search: str

    bearer = OAuth2PasswordBearer(tokenUrl='token', scopes={'read': 'Search'})

    def read_body(body: Body, token: Annotated[str, Security(bearer, scopes=['read'])]):
        return body.search

    @app.queries(_Private)
    def search(value: Annotated[str, Depends(read_body)]) -> str:
        return value

    api = FastAPI()

    @api.post('/search')
    async def route(ex: Annotated[QueryExecutor, Depends(app.executor_for(_Private))]):
        return await ex.fetch(_Private())

    return api


def test_scoped_dependencies_expose_body_and_security_in_openapi(search_api):
    operation = search_api.openapi()['paths']['/search']['post']

    assert operation['requestBody']['required']
    assert operation['security'] == [{'OAuth2PasswordBearer': ['read']}]


def test_search_requires_a_request_body(search_api):
    headers = {'Authorization': 'Bearer example'}

    with TestClient(search_api) as client:
        response = client.post('/search', headers=headers)

    assert response.status_code == 422


def test_search_receives_the_request_body(search_api):
    headers = {'Authorization': 'Bearer example'}

    with TestClient(search_api) as client:
        response = client.post('/search', headers=headers, json={'search': 'ok'})

    assert response.status_code == 200
    assert response.json() == 'ok'


@pytest.fixture()
def nested_page(app):
    def prefix():
        return 'v'

    def suffix():
        return '!'

    def names(ids, end: Annotated[str, Depends(suffix)]):
        return {key: key + end for key in ids}

    class Label(BaseModel):
        name: Annotated[str, Resolve(resolver=names)]

    class Labels(EntityQuery[int, Label]):
        ids: frozenset[int]

    class Person(BaseModel):
        label: Annotated[Label, Resolve(Labels)]

    class People(EntityQuery[int, Person]):
        ids: frozenset[int]

    class Team(BaseModel):
        owners: Annotated[list[Person], Resolve(People)]

    class Page(BaseModel):
        teams: list[Team]

    class Fetch(Query[Page]):
        pass

    @app.queries(Fetch)
    def page() -> dict:
        return {'teams': [{'owners': [1, 2, 1]}]}

    def people(q: People) -> dict[int, dict]:
        return {i: {'label': i} for i in q.ids}

    def labels(q: Labels, start: Annotated[str, Depends(prefix)]) -> dict[int, dict]:
        return {i: {'name': f'{start}{i}'} for i in q.ids}

    return Fetch, people, labels


def test_scoped_provider_rejects_an_unregistered_nested_entity(app, nested_page):
    query, _, _ = nested_page

    with pytest.raises(ResolveRegistrationError, match='People'):
        app.executor_for(query)


def test_scoped_provider_follows_nested_entity_and_resolver_edges(app, nested_page):
    query, people, labels = nested_page
    app.queries(people)
    app.queries(labels)
    api = FastAPI()

    @api.get('/')
    async def index(ex: Annotated[QueryExecutor, Depends(app.executor_for(query))]):
        return await ex.fetch(query())

    with TestClient(api) as client:
        response = client.get('/')

    assert response.status_code == 200
    assert [x['label']['name'] for x in response.json()['teams'][0]['owners']] == ['v1!', 'v2!', 'v1!']


@pytest.fixture()
def dynamic_app(app):
    @app.queries(_Public)
    async def number(ex: QueryExecutor) -> int:
        return int(await ex.fetch(_Private()))

    original = app.executor_for(_Public)

    @app.router.queries(_Private)
    async def value() -> str:
        return '5'

    return app, original


def test_scoped_provider_is_stable_after_later_registrations(dynamic_app):
    app, original = dynamic_app

    provider = app.executor_for(_Public)

    assert provider is original


@pytest.mark.anyio
async def test_dynamic_fetch_requires_explicit_root(dynamic_app):
    _, original = dynamic_app
    executor = original()

    with pytest.raises(QueryNotRegisteredError, match='executor_for'):
        await executor.fetch(_Public())


def test_scoped_provider_ignores_root_order_and_duplicates(dynamic_app):
    app, _ = dynamic_app
    both = app.executor_for(_Private, _Public)

    reordered = app.executor_for(_Public, _Private, _Private)

    assert reordered is both


@pytest.mark.anyio
async def test_dynamic_fetch_uses_the_explicit_root(dynamic_app):
    app, _ = dynamic_app
    executor = app.executor_for(_Private, _Public)()

    result = await executor.fetch(_Public())

    assert result == 5


def test_sync_provider_is_stable(dynamic_app):
    app, _ = dynamic_app
    original = app.sync_executor_for(_Public)

    provider = app.sync_executor_for(_Public)

    assert provider is original


def test_scoped_providers_share_fastapi_request_cache_and_honor_overrides(app):
    calls = []
    same_executor = []
    paired_results = []

    @app.queries(_Public)
    async def number() -> int:
        calls.append('handler')
        return len(calls)

    api = FastAPI()
    provider = app.executor_for(_Public)
    sync_provider = app.sync_executor_for(_Public)

    @api.get('/')
    def index(
        first: Annotated[QueryExecutor, Depends(provider)],
        second: Annotated[QueryExecutor, Depends(app.executor_for(_Public))],
        sync: Annotated[SyncQueryExecutor, Depends(sync_provider)],
    ):
        same_executor.append(first is second)
        paired_results.append((sync.fetch(_Public()), SyncQueryExecutor.create(first).fetch(_Public())))
        return sync.fetch(_Public())

    mock = QueryExecutorMock()
    mock.stub_query(_Public, 27)

    with TestClient(api) as client:
        first = client.get('/')
        second = client.get('/')
        api.dependency_overrides[provider] = lambda: mock
        overridden = client.get('/')

    assert [first.json(), second.json(), overridden.json()] == [1, 2, 27]
    assert same_executor == [True, True, True]
    assert paired_results == [(1, 1), (2, 2), (27, 27)]
    assert len(calls) == 2


def test_scoped_provider_requires_at_least_one_root(app):
    with pytest.raises(QueryRegistrationError, match='at least one'):
        app.executor_for()


def test_sync_provider_rejects_unknown_roots(app):
    with pytest.raises(QueryNotRegisteredError, match='_Private'):
        app.sync_executor_for(_Private)


@pytest.fixture()
def app_with_incomplete_handler(app):
    @app.queries(_Public)
    async def public() -> int:
        return 1

    @app.queries(_Private)
    async def incomplete(service: str) -> str:
        return service

    return app


@pytest.mark.anyio
async def test_scoped_validation_skips_unselected_handlers(app_with_incomplete_handler):
    executor = app_with_incomplete_handler.executor_for(_Public)()

    result = await executor.fetch(_Public())

    assert result == 1


def test_scoped_validation_rejects_selected_incomplete_handler(app_with_incomplete_handler):
    with pytest.raises(QueryRegistrationError, match='service'):
        app_with_incomplete_handler.executor_for(_Private)
