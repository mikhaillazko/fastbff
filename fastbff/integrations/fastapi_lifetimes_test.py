"""Public behavior added in FastAPI 0.163 and 0.166."""

import asyncio
from inspect import signature
from typing import Annotated
from typing import get_args

import httpx
import pytest
from fastapi import Depends
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fastbff import Query
from fastbff import QueryExecutor

_params = signature(Depends).parameters
_requires_lifespan = pytest.mark.skipif(
    'lifespan' not in str(_params.get('scope')), reason='FastAPI lacks lifespan dependencies'
)
_requires_limit = pytest.mark.skipif(
    'max_concurrency' not in _params, reason='FastAPI lacks dependency concurrency limits'
)


class _First(Query[int]):
    pass


class _Second(Query[int]):
    pass


@_requires_lifespan
@pytest.mark.parametrize('scoped', [True, False])
def test_lifespan_resource_reused_until_shutdown_with_request_local_executor(app, scoped):
    events = []
    executors = []
    resources = []

    async def shared_pool():
        pool = object()
        resources.append(pool)
        events.append('start')
        try:
            yield pool
        finally:
            events.append('stop')

    @app.queries(_First)
    async def handler(pool: Annotated[object, Depends(shared_pool, scope='lifespan')]) -> int:
        assert pool is resources[-1]
        events.append('fetch')
        return len(resources)

    api = FastAPI()
    provider = app.executor_for(_First) if scoped else QueryExecutor

    @api.get('/')
    async def index(ex: Annotated[QueryExecutor, Depends(provider)]):
        executors.append(ex)
        return [await ex.fetch(_First()), await ex.fetch(_First())]

    if not scoped:
        app.mount(api)

    for lifetime in (1, 2):
        events.clear()
        with TestClient(api) as client:
            assert events == ['start']
            assert client.get('/').json() == [lifetime, lifetime]
            assert client.get('/').json() == [lifetime, lifetime]
            assert events == ['start', 'fetch', 'fetch']
        assert events == ['start', 'fetch', 'fetch', 'stop']
    assert len(set(executors)) == 4


@_requires_lifespan
def test_overridden_lifespan_dependency_is_bound_at_startup(app):
    async def config():
        pytest.fail('A pre-startup replacement should supply the resource')

    @app.queries(_First)
    async def value(n: Annotated[int, Depends(config, scope='lifespan')]) -> int:
        return n

    api = FastAPI()

    @api.get('/')
    async def index(ex: Annotated[QueryExecutor, Depends(app.executor_for(_First))]):
        return await ex.fetch(_First())

    app.mount(api)
    app.bind(config, lambda: 10)
    with TestClient(api) as client:
        assert client.get('/').json() == 10
        app.bind(config, lambda: 20)
        assert client.get('/').json() == 10
    with TestClient(api) as client:
        assert client.get('/').json() == 20


@_requires_limit
@pytest.mark.parametrize('scoped', [True, False])
def test_shared_depends_limits_requests_through_yield_cleanup(app, scoped):
    events = []

    async def resource():
        events.append('enter')
        try:
            yield 1
        finally:
            await asyncio.sleep(0)
            events.append('exit')

    # This one marker must carry its per-loop limit across both routes.
    limited = Annotated[int, Depends(resource, max_concurrency=1)]

    @app.queries(_First)
    async def first(value: limited) -> int:
        events.append('first')
        return value

    @app.queries(_Second)
    async def second(value: limited) -> int:
        events.append('second')
        return value + 1

    api = FastAPI()

    def register(path, query):
        provider = app.executor_for(query) if scoped else QueryExecutor

        @api.get(path)
        async def route(ex: Annotated[QueryExecutor, Depends(provider)]):
            return await ex.fetch(query())

    register('/first', _First)
    register('/second', _Second)
    if not scoped:
        app.mount(api)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url='http://test') as client:
            responses = await asyncio.wait_for(
                asyncio.gather(*(client.get(path) for path in ['/first', '/second'] * 4)), timeout=5
            )
            assert [r.json() for r in responses] == [1, 2] * 4

    asyncio.run(run())
    assert events[::3] == ['enter'] * 8
    assert sorted(events[1::3]) == ['first'] * 4 + ['second'] * 4
    assert events[2::3] == ['exit'] * 8


def _limited_resource():
    return 7


@_requires_limit
def test_postponed_depends_keeps_the_same_limit_across_providers_and_rebuilds(app):
    @app.queries(_First)
    async def first(value: 'Annotated[int, Depends(_limited_resource, max_concurrency=1)]') -> int:
        return value

    def marker(provider):
        (parameter,) = signature(provider).parameters.values()
        return get_args(parameter.annotation)[1]

    original = marker(app.finalize())
    assert marker(app.executor_for(_First)) is original

    @app.queries(_Second)
    async def other() -> int:
        return 2

    assert marker(app.executor_for(_First, _Second)) is original
    assert marker(app.finalize()) is original
