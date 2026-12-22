"""Integration contracts for directly declared route dependencies."""

import asyncio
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


def test_route_only_requires_its_own_dependencies_and_documents_them(app):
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
    with TestClient(api) as client:
        assert client.get('/').json() == 42
        assert client.get('/', headers={'x-region': 'a'}).json() == 42
        assert events == []
        assert client.get('/other').status_code == 422
        assert client.get('/other', headers={'x-region': 'b'}).json() == 'b'
        assert events == ['b']

    paths = api.openapi()['paths']
    assert 'parameters' not in paths['/']['get']
    (param,) = paths['/other']['get']['parameters']
    assert (param['name'], param['in'], param['required']) == ('x-region', 'header', True)


def test_scoped_dependencies_expose_body_and_security_in_openapi(app):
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

    operation = api.openapi()['paths']['/search']['post']
    assert operation['requestBody']['required']
    assert operation['security'] == [{'OAuth2PasswordBearer': ['read']}]
    with TestClient(api) as client:
        headers = {'Authorization': 'Bearer example'}
        assert client.post('/search', headers=headers).status_code == 422
        assert client.post('/search', headers=headers, json={'search': 'ok'}).json() == 'ok'


def test_scoped_provider_follows_nested_entity_and_resolver_edges(app):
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

    with pytest.raises(ResolveRegistrationError, match='People'):
        app.executor_for(Fetch)

    @app.queries
    def people(q: People) -> dict[int, dict]:
        return {i: {'label': i} for i in q.ids}

    @app.queries
    def labels(q: Labels, start: Annotated[str, Depends(prefix)]) -> dict[int, dict]:
        return {i: {'name': f'{start}{i}'} for i in q.ids}

    api = FastAPI()

    @api.get('/')
    async def index(ex: Annotated[QueryExecutor, Depends(app.executor_for(Fetch))]):
        return await ex.fetch(Fetch())

    with TestClient(api) as client:
        data = client.get('/').json()
    assert [x['label']['name'] for x in data['teams'][0]['owners']] == ['v1!', 'v2!', 'v1!']


def test_dynamic_fetch_requires_explicit_root_and_provider_is_stable(app):
    @app.queries(_Public)
    async def number(ex: QueryExecutor) -> int:
        return int(await ex.fetch(_Private()))

    one = app.executor_for(_Public)

    @app.router.queries(_Private)
    async def value() -> str:
        return '5'

    assert app.executor_for(_Public) is one
    with pytest.raises(QueryNotRegisteredError, match='executor_for'):
        asyncio.run(one().fetch(_Public()))
    both = app.executor_for(_Private, _Public)
    assert app.executor_for(_Public, _Private, _Private) is both
    assert asyncio.run(both().fetch(_Public())) == 5


def test_scoped_providers_share_fastapi_request_cache_and_honor_overrides(app):
    calls = []

    @app.queries(_Public)
    async def number() -> int:
        calls.append('handler')
        return len(calls)

    api = FastAPI()
    provider = app.executor_for(_Public)
    sync_provider = app.sync_executor_for(_Public)
    assert sync_provider is app.sync_executor_for(_Public)

    @api.get('/')
    def index(
        first: Annotated[QueryExecutor, Depends(provider)],
        second: Annotated[QueryExecutor, Depends(app.executor_for(_Public))],
        sync: Annotated[SyncQueryExecutor, Depends(sync_provider)],
    ):
        assert first is second
        assert sync.fetch(_Public()) == SyncQueryExecutor.create(first).fetch(_Public())
        return sync.fetch(_Public())

    with TestClient(api) as client:
        assert client.get('/').json() == 1
        assert client.get('/').json() == 2
        mock = QueryExecutorMock()
        mock.stub_query(_Public, 27)
        api.dependency_overrides[provider] = lambda: mock
        assert client.get('/').json() == 27
    assert len(calls) == 2


def test_scoped_validation_is_limited_to_selected_handlers(app):
    with pytest.raises(QueryRegistrationError, match='at least one'):
        app.executor_for()
    with pytest.raises(QueryNotRegisteredError, match='_Private'):
        app.sync_executor_for(_Private)

    @app.queries(_Public)
    async def public() -> int:
        return 1

    @app.queries(_Private)
    async def incomplete(service: str) -> str:
        return service

    assert asyncio.run(app.executor_for(_Public)().fetch(_Public())) == 1
    with pytest.raises(QueryRegistrationError, match='service'):
        app.executor_for(_Private)
