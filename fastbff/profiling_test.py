"""A profile links actual fetches to the relation groups that initiated them."""

import asyncio
import json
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
from fastbff import SyncQueryExecutor
from fastbff import profile


class Directory(EntityQuery[str, str]):
    ids: frozenset[str]
    max_batch_size = 2


class Page(Query[list[dict]]):
    token: str = 'private-input'


class Card(BaseModel):
    owner: Annotated[str, Resolve(Directory)]
    reviewers: Annotated[list[str], Resolve(Directory)]


def test_shared_fields_link_to_a_single_fetch_with_multiple_miss_chunks():
    observed = []
    app = FastBFF(on_event=observed.append)

    @app.queries
    async def directory(query: Directory) -> dict[str, str]:
        return dict.fromkeys(query.ids, 'private-result')

    @app.queries(Page)
    async def page() -> list[dict]:
        return [{'owner': 'private-id', 'reviewers': ['a', 'b', 'c', 'a', 'private-id']}]

    view = app.project(Page, into=Card)

    async def run():
        ex = view.provider()
        await ex.fetch(Directory(ids={'a'}))
        with profile() as trace:
            assert (await view.fetch(ex, Page()))[0].owner == 'private-result'
            await view.fetch(ex, Page())
        await ex.fetch(Directory(ids={'private-id'}))
        return trace

    trace = asyncio.run(run())
    first, fields, batch, hit = trace.spans
    assert [s.span_id for s in trace.spans] == [1, 2, 3, 4]
    assert [s.parent_id for s in trace.spans] == [None, first.span_id, fields.span_id, None]
    assert [s.start_seconds for s in trace.spans] == sorted(s.start_seconds for s in trace.spans)
    assert first.events[0].view is Card
    assert [(e.field, e.batch_size) for e in fields.events] == [('owner', 1), ('reviewers', 4)]
    assert trace.queries_for(Card, 'owner') == trace.queries_for(Card, 'reviewers') == batch.events
    assert trace.queries_for(Card, 'absent') == ()
    (event,) = batch.events
    assert (event.query_type, event.cache, event.requested, event.missing) == (Directory, 'partial', 4, 3)
    assert trace.calls_for(Directory) == event.handler_calls == 2
    assert trace.calls_for(Page) == 1
    assert hit.events[0].cache == 'hit' and hit.events[0].handler_calls == 0
    assert observed[1:-1] == [event, *fields.events, *first.events, *hit.events]
    with pytest.raises(FrozenInstanceError):
        first.parent_id = 5
    exported = trace.to_dict()
    assert exported['spans'][0]['events'][0]['view'].endswith('.Card')
    assert 'private-' not in json.dumps(exported)
    assert 'private-' not in repr(trace.spans)


def test_parallel_resolvers_keep_dynamic_fetches_under_the_correct_parent():
    app = FastBFF(parallel=True)

    @app.queries
    async def directory(query: Directory) -> dict[str, str]:
        await asyncio.sleep(0)
        return dict.fromkeys(query.ids, 'user')

    async def names(ids: frozenset[str], ex: QueryExecutor) -> dict[str, str]:
        return await ex.fetch(Directory(ids=ids))

    class Row(BaseModel):
        owner: Annotated[str, Resolve(resolver=names)]
        reviewer: Annotated[str, Resolve(resolver=names)]
        empty: Annotated[str | None, Resolve(resolver=names)]

    @app.queries(Page)
    async def page() -> list[dict]:
        return [{'owner': 'a', 'reviewer': 'a', 'empty': None}]

    view = app.project(Page, into=Row, include=(Directory,))
    with profile() as trace:
        asyncio.run(view.fetch(view.provider(), Page()))
    (owner,) = trace.queries_for(Row, 'owner')
    (reviewer,) = trace.queries_for(Row, 'reviewer')
    assert {owner.cache, reviewer.cache} == {'shared', 'miss'}
    assert trace.calls_for(Directory) == owner.handler_calls + reviewer.handler_calls == 1
    assert trace.queries_for(Row, 'empty') == ()
    assert len(trace.spans) == 6


def test_profiles_are_local_to_concurrent_requests_and_restore_outer_context(app):
    entered, finish = asyncio.Event(), asyncio.Event()

    @app.queries
    async def directory(query: Directory) -> dict[str, str]:
        if 'a' in query.ids:
            entered.set()
            await finish.wait()
        return dict.fromkeys(query.ids, 'user')

    async def request(keys):
        with profile() as trace:
            await app.finalize()().fetch(Directory(ids=keys))
        return trace

    async def run():
        with profile() as outer:
            first = asyncio.create_task(request({'a'}))
            await entered.wait()
            second = await request({'b', 'c', 'd'})
            finish.set()
            assert second.calls_for(Directory) == 2
            assert (await first).calls_for(Directory) == 1
            await app.finalize()().fetch(Directory(ids=set()))
        assert len(outer.spans) == 1 and outer.calls_for(Directory) == 0

    asyncio.run(run())


def test_errors_and_cancellation_retain_only_exception_types_and_counts(app):
    entered = asyncio.Event()

    @app.queries
    async def directory(query: Directory) -> dict[str, str]:
        if 'a' in query.ids:
            raise LookupError('private-message')
        entered.set()
        await asyncio.Event().wait()
        return {}

    async def run():
        ex = app.finalize()()
        with profile() as outer:
            with pytest.raises(LookupError, match='private-message'), profile() as failed:
                await ex.fetch(Directory(ids={'a'}))
            task = asyncio.create_task(ex.fetch(Directory(ids={'b'})))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert failed.calls_for(Directory) == outer.calls_for(Directory) == 1
        assert failed.spans[0].events[0].error_type is LookupError
        assert 'private-message' not in json.dumps(failed.to_dict())
        assert outer.to_dict()['spans'][0]['events'][0]['status'] == 'cancelled'

    asyncio.run(run())


def test_background_tasks_cannot_change_a_closed_profile(app):
    entered, finish = asyncio.Event(), asyncio.Event()

    @app.queries
    async def directory(query: Directory) -> dict[str, str]:
        entered.set()
        await finish.wait()
        return {}

    async def run():
        ex = app.finalize()()

        async def detached():
            await ex.fetch(Directory(ids={'a'}))
            await ex.fetch(Directory(ids={'b'}))

        with profile() as trace:
            task = asyncio.create_task(detached())
            await entered.wait()
        finish.set()
        await task
        assert trace.spans == ()

    asyncio.run(run())


def test_sync_endpoint_captures_worker_bridge_without_installing_an_observer(app):
    api = FastAPI()

    @app.queries(Page)
    def page() -> list[dict]:
        return []

    @api.get('/')
    def endpoint(ex: Annotated[SyncQueryExecutor, Depends(app.sync_executor_for(Page))]):
        with profile() as trace:
            ex.fetch(Page())
            ex.fetch(Page())
        return [e.cache for span in trace.spans for e in span.events if isinstance(e, QueryEvent)]

    with TestClient(api) as client:
        assert client.get('/').json() == ['miss', 'hit']
