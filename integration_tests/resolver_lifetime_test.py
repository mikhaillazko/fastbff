"""One session per request is safe only when sibling calls don't overlap."""

import asyncio
from typing import Annotated

from fastapi import Depends
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy.orm import Session

from fastbff import FastBFF
from fastbff import Query
from fastbff import QueryExecutor
from fastbff import Resolve


def _app(first, second, *, parallel=False):
    app = FastBFF(parallel=parallel)

    class Row(BaseModel):
        a: Annotated[int, Resolve(resolver=first)]
        b: Annotated[int, Resolve(resolver=second)]

    class Page(Query[list[Row]]):
        pass

    @app.queries(Page)
    async def get_page() -> list[dict]:
        return [{'a': 1, 'b': 1}, {'a': 1, 'b': 2}]

    api = FastAPI()

    @api.get('/')
    async def endpoint(executor: Annotated[QueryExecutor, Depends(QueryExecutor)]):
        return await executor.fetch(Page())

    app.mount(api)
    return api


def test_default_serializes_batches_sharing_a_session():
    # Arrange
    events = []
    sessions = []

    def session():
        with Session() as value:
            yield value
            events.append('closed')

    DB = Annotated[Session, Depends(session)]

    async def first(ids, db: DB):
        sessions.append(db)
        events.append('first started')
        await asyncio.sleep(0)
        events.append('first done')
        return {key: key for key in ids}

    def second(ids, db: DB):
        sessions.append(db)
        events.append('second')
        return {key: key for key in ids}

    api = _app(first, second)

    # Act
    with TestClient(api) as client:
        response = client.get('/')

    # Assert
    assert response.status_code == 200
    assert response.json() == [{'a': 1, 'b': 1}, {'a': 1, 'b': 2}]
    assert sessions[0] is sessions[1]
    assert events == ['first started', 'first done', 'second', 'closed']


def test_parallel_opt_in_lets_independent_batches_overlap():
    # Arrange
    rendezvous = asyncio.Barrier(2)
    calls = []

    async def fetch(ids):
        calls.append(ids)
        await asyncio.wait_for(rendezvous.wait(), timeout=3)
        return {key: key for key in ids}

    api = _app(fetch, fetch, parallel=True)

    # Act
    with TestClient(api) as client:
        response = client.get('/')

    # Assert
    assert response.status_code == 200
    assert response.json() == [{'a': 1, 'b': 1}, {'a': 1, 'b': 2}]
    assert calls == [{1}, {1, 2}]


def test_sibling_cleanup_precedes_dependency_cleanup_and_preserves_http_error():
    # Arrange
    from fastapi import HTTPException

    started = asyncio.Event()
    events = []

    async def resource():
        try:
            yield 'resource'
        finally:
            events.append('closed')

    async def first(ids):
        await started.wait()
        raise HTTPException(409, 'conflict')

    async def second(ids, dep: Annotated[str, Depends(resource)]):
        started.set()
        try:
            await asyncio.sleep(5)
        finally:
            events.append('finished')

    api = _app(first, second, parallel=True)

    # Act
    with TestClient(api) as client:
        response = client.get('/')

    # Assert
    assert response.status_code == 409
    assert response.json() == {'detail': 'conflict'}
    assert events == ['finished', 'closed']


def test_running_sync_worker_finishes_before_dependency_cleanup():
    # Arrange
    import threading

    from fastapi import HTTPException

    started = threading.Event()
    release = threading.Event()
    events = []

    async def resource():
        try:
            yield 'resource'
        finally:
            events.append('closed')

    async def first(ids):
        async with asyncio.timeout(3):
            while not started.is_set():
                await asyncio.sleep(0.001)
        asyncio.get_running_loop().call_later(0.05, release.set)
        raise HTTPException(409, 'conflict')

    def second(ids, dep: Annotated[str, Depends(resource)]):
        started.set()
        if not release.wait(3):
            raise TimeoutError('Worker was never released')
        events.append('finished')
        return {}

    api = _app(first, second, parallel=True)

    # Act
    with TestClient(api) as client:
        response = client.get('/')
        events_at_response = events.copy()

    # Assert
    assert response.status_code == 409
    assert events_at_response == ['finished', 'closed']


def test_simultaneous_errors_are_preserved():
    # Arrange
    import pytest

    async def fail(ids):
        raise ValueError(f'field {len(ids)}')

    api = _app(fail, fail, parallel=True)

    # Act
    with TestClient(api) as client, pytest.raises(ExceptionGroup) as info:
        client.get('/')

    # Assert
    assert {str(exc) for exc in info.value.exceptions} == {'field 1', 'field 2'}
