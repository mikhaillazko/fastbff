"""Observability stays optional and does not change application results."""

import asyncio
from dataclasses import FrozenInstanceError
from typing import Annotated

import pytest
from fastapi import Depends
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from fastbff import EntityQuery
from fastbff import FastBFF
from fastbff import Query
from fastbff import QueryEvent
from fastbff import QueryExecutor
from fastbff import Resolve
from fastbff import ResolveEvent
from fastbff import SyncQueryExecutor


class _Numbers(EntityQuery[int, str]):
    ids: frozenset[int]


class _Row(BaseModel):
    names: Annotated[list[str], Resolve(_Numbers)]


class _Page(Query[_Row]):
    value: str = 'secret'


@pytest.fixture()
def observed_route():
    events = []
    app = FastBFF(on_event=events.append)
    api = FastAPI()

    @app.queries
    def numbers(query: _Numbers) -> dict[int, str]:
        return {key: f'secret-{key}' for key in query.ids}

    @app.queries
    def page(q: _Page) -> dict:
        return {'names': [12, 12, 13]}

    @api.get('/')
    def index(ex: Annotated[SyncQueryExecutor, Depends(app.sync_executor_for(_Page))]):
        ex.fetch(_Page())
        return ex.fetch(_Page())

    return api, events


def test_scoped_sync_route_reports_batches_hits_and_nested_queries(observed_route):
    # Arrange
    api, events = observed_route

    # Act
    with TestClient(api) as client:
        response = client.get('/')

    # Assert
    assert response.status_code == 200
    assert response.json() == {'names': ['secret-12', 'secret-12', 'secret-13']}
    batch, relation, first, last = events
    assert isinstance(batch, QueryEvent)
    assert batch.query_type is _Numbers and batch.cache == 'miss'
    assert (batch.requested, batch.missing, batch.shared) == (2, 2, 0)
    assert isinstance(relation, ResolveEvent)
    assert (relation.model, relation.field, relation.batch_size) == (_Row, 'names', 2)
    assert first.query_type is last.query_type is _Page
    assert first.cache == 'miss' and last.cache == 'hit'
    assert last.requested is None
    assert all(event.duration_seconds >= 0 and event.status == 'ok' for event in events)
    assert 'secret' not in repr(events)


def test_observers_receive_frozen_query_events(observed_route):
    # Arrange
    api, events = observed_route
    with TestClient(api) as client:
        client.get('/')
    last = events[-1]

    # Act
    with pytest.raises(FrozenInstanceError):
        last.cache = 'miss'

    # Assert
    assert last.cache == 'hit'


@pytest.mark.anyio
async def test_concurrent_entity_counts_include_hits_and_negative_entries():
    # Arrange
    events = []
    app = FastBFF(on_event=events.append)
    entered, release = asyncio.Event(), asyncio.Event()

    @app.queries
    async def numbers(query: _Numbers) -> dict[int, str]:
        if 2 in query.ids:
            entered.set()
            await release.wait()
        return {key: str(key) for key in query.ids if key != 1}

    ex = app.finalize()()
    await ex.fetch(_Numbers(ids={1}))
    owner = asyncio.create_task(ex.fetch(_Numbers(ids={2})))
    await entered.wait()

    # Act
    both = asyncio.create_task(ex.fetch(_Numbers(ids={1, 2, 3})))
    shared = asyncio.create_task(ex.fetch(_Numbers(ids={2})))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(owner, both, shared)
    await ex.fetch(_Numbers(ids={1, 2, 3}))
    await ex.fetch(_Numbers(ids=set()))

    # Assert
    (partial,) = [e for e in events if e.cache == 'partial']
    assert (partial.requested, partial.missing, partial.shared) == (3, 1, 1)
    assert sorted(e.cache for e in events) == ['hit', 'hit', 'miss', 'miss', 'partial', 'shared']
    assert events[-1].requested == 0


@pytest.mark.anyio
async def test_plain_shared_waiter_cancellation_is_reported_once(app):
    # Arrange
    events = []
    entered, release = asyncio.Event(), asyncio.Event()

    class Number(Query[int]):
        pass

    @app.queries(Number)
    async def number() -> int:
        entered.set()
        await release.wait()
        return 2

    executor = QueryExecutor.create(app.query_annotations, on_event=events.append)
    task = asyncio.create_task(executor.fetch(Number()))
    await entered.wait()
    waiter = asyncio.create_task(executor.fetch(Number()))
    await asyncio.sleep(0)

    # Act
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    release.set()
    result = await task

    # Assert
    assert result == 2
    cancelled, ok = events
    assert (cancelled.cache, cancelled.status, cancelled.error_type) == ('shared', 'cancelled', asyncio.CancelledError)
    assert (ok.cache, ok.status, ok.error_type) == ('miss', 'ok', None)


@pytest.mark.anyio
async def test_errors_have_field_and_query_notes_without_inputs():
    # Arrange
    events = []
    app = FastBFF(on_event=events.append)

    def fail(ids):
        raise LookupError('private')

    class Row(BaseModel):
        text: Annotated[str, Resolve(resolver=fail)]

    class Get(Query[Row]):
        pass

    @app.queries(Get)
    async def page() -> dict:
        return {'text': 'secret'}

    executor = app.finalize()()

    # Act
    with pytest.raises(LookupError) as caught:
        await executor.fetch(Get())

    # Assert
    caught.match('private')
    assert caught.value.__notes__ == ['While resolving Row.text.', 'While fetching Get.']
    assert len(events) == 2
    assert all(e.status == 'error' and e.error_type is LookupError for e in events)
    assert 'private' not in repr(events)
    assert 'secret' not in repr(events)


@pytest.fixture()
def executor_with_broken_observer():
    def broken(event):
        raise RuntimeError('observer failed')

    app = FastBFF(on_event=broken)

    @app.queries
    async def numbers(query: _Numbers) -> dict[int, str]:
        if 2 in query.ids:
            raise ValueError('handler error')
        return {1: 'one'}

    return app.finalize()()


@pytest.mark.anyio
async def test_observer_failure_logged_without_affecting_result(executor_with_broken_observer, caplog):
    # Arrange
    query = _Numbers(ids={1})

    # Act
    result = await executor_with_broken_observer.fetch(query)

    # Assert
    assert result == {1: 'one'}
    assert caplog.messages.count('fastbff on_event observer failed (RuntimeError)') == 1


@pytest.mark.anyio
async def test_observer_failure_does_not_mask_or_log_handler_errors(executor_with_broken_observer, caplog):
    # Arrange
    query = _Numbers(ids={2})

    # Act
    with pytest.raises(ValueError) as exc_info:
        await executor_with_broken_observer.fetch(query)

    # Assert
    exc_info.match('handler error')
    assert caplog.messages.count('fastbff on_event observer failed (RuntimeError)') == 1
    assert 'handler error' not in caplog.text


@pytest.mark.parametrize(
    'register', [FastBFF, lambda **kwargs: QueryExecutor.create({}, **kwargs)], ids=['app', 'executor']
)
def test_reject_async_observers_immediately(register):
    # Arrange
    async def observer(event):
        pass

    # Act
    with pytest.raises(TypeError) as exc_info:
        register(on_event=observer)

    # Assert
    exc_info.match('synchronous')
