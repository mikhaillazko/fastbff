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


@pytest.fixture()
def card_projection():
    observed = []
    app = FastBFF(on_event=observed.append)

    @app.queries
    async def directory(query: Directory) -> dict[str, str]:
        return dict.fromkeys(query.ids, 'private-result')

    @app.queries(Page)
    async def page() -> list[dict]:
        return [{'owner': 'private-id', 'reviewers': ['a', 'b', 'c', 'a', 'private-id']}]

    return app.project(Page, into=Card), observed


@pytest.mark.anyio
async def test_profile_orders_spans_and_counts_miss_chunks_within_its_scope(card_projection):
    # Arrange
    view, observed = card_projection
    ex = view.provider()
    await ex.fetch(Directory(ids={'a'}))

    # Act
    with profile() as trace:
        rows = await view.fetch(ex, Page())
        await view.fetch(ex, Page())
    # The observer also receives calls made on either side of the profile.
    await ex.fetch(Directory(ids={'private-id'}))

    # Assert
    assert rows[0].owner == 'private-result'
    first, fields, batch, hit = trace.spans
    assert [s.span_id for s in trace.spans] == [1, 2, 3, 4]
    assert [s.parent_id for s in trace.spans] == [None, first.span_id, fields.span_id, None]
    assert [s.start_seconds for s in trace.spans] == sorted(s.start_seconds for s in trace.spans)
    assert first.events[0].view is Card
    (event,) = batch.events
    assert (event.query_type, event.cache, event.requested, event.missing) == (Directory, 'partial', 4, 3)
    assert trace.calls_for(Directory) == event.handler_calls == 2
    assert trace.calls_for(Page) == 1
    assert hit.events[0].cache == 'hit'
    assert hit.events[0].handler_calls == 0
    assert observed[1:-1] == [event, *fields.events, *first.events, *hit.events]


@pytest.fixture()
async def card_profile(card_projection):
    view, _ = card_projection
    executor = view.provider()
    await executor.fetch(Directory(ids={'a'}))
    with profile() as trace:
        await view.fetch(executor, Page())
    return trace


@pytest.mark.anyio
async def test_shared_fields_link_to_a_single_fetch_with_multiple_miss_chunks(card_profile):
    # Arrange
    _, fields, batch = card_profile.spans

    # Act
    owner = card_profile.queries_for(Card, 'owner')
    reviewers = card_profile.queries_for(Card, 'reviewers')
    absent = card_profile.queries_for(Card, 'absent')

    # Assert
    assert [(e.field, e.batch_size) for e in fields.events] == [('owner', 1), ('reviewers', 4)]
    assert owner == reviewers == batch.events
    assert absent == ()


@pytest.mark.anyio
async def test_recorded_spans_are_frozen(card_profile):
    # Arrange
    first = card_profile.spans[0]

    # Act
    with pytest.raises(FrozenInstanceError):
        first.parent_id = 5

    # Assert
    assert first.parent_id is None


@pytest.mark.anyio
async def test_profile_export_uses_qualified_names_and_omits_private_data(card_profile):
    # Arrange
    private_prefix = 'private-'

    # Act
    exported = card_profile.to_dict()

    # Assert
    assert exported['spans'][0]['events'][0]['view'].endswith('.Card')
    assert private_prefix not in json.dumps(exported)
    assert private_prefix not in repr(card_profile.spans)


@pytest.mark.anyio
async def test_parallel_resolvers_keep_dynamic_fetches_under_the_correct_parent():
    # Arrange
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
    executor = view.provider()

    # Act
    with profile() as trace:
        await view.fetch(executor, Page())
    (owner,) = trace.queries_for(Row, 'owner')
    (reviewer,) = trace.queries_for(Row, 'reviewer')

    # Assert
    assert {owner.cache, reviewer.cache} == {'shared', 'miss'}
    assert trace.calls_for(Directory) == owner.handler_calls + reviewer.handler_calls == 1
    assert trace.queries_for(Row, 'empty') == ()
    assert len(trace.spans) == 6


@pytest.mark.anyio
async def test_profiles_are_local_to_concurrent_requests_and_restore_outer_context(app):
    # Arrange
    entered, finish = asyncio.Event(), asyncio.Event()

    @app.queries
    async def directory(query: Directory) -> dict[str, str]:
        if 'a' in query.ids:
            entered.set()
            await finish.wait()
        return dict.fromkeys(query.ids, 'user')

    async def request(keys):
        with profile() as trace:
            executor = app.finalize()()
            await executor.fetch(Directory(ids=keys))
        return trace

    outer_executor = app.finalize()()

    # Act
    with profile() as outer:
        first_request = asyncio.create_task(request({'a'}))
        await entered.wait()
        second = await request({'b', 'c', 'd'})
        finish.set()
        first = await first_request
        await outer_executor.fetch(Directory(ids=set()))

    # Assert
    assert second.calls_for(Directory) == 2
    assert first.calls_for(Directory) == 1
    assert len(outer.spans) == 1
    assert outer.calls_for(Directory) == 0


@pytest.mark.anyio
async def test_errors_and_cancellation_retain_only_exception_types_and_counts(app):
    # Arrange
    entered = asyncio.Event()

    @app.queries
    async def directory(query: Directory) -> dict[str, str]:
        if 'a' in query.ids:
            raise LookupError('private-message')
        entered.set()
        await asyncio.Event().wait()
        return {}

    ex = app.finalize()()

    # Act
    with profile() as outer:
        with profile() as failed, pytest.raises(LookupError) as exc_info:
            await ex.fetch(Directory(ids={'a'}))
        task = asyncio.create_task(ex.fetch(Directory(ids={'b'})))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    failed_export = failed.to_dict()
    outer_export = outer.to_dict()

    # Assert
    exc_info.match('private-message')
    assert failed.calls_for(Directory) == outer.calls_for(Directory) == 1
    assert failed.spans[0].events[0].error_type is LookupError
    assert 'private-message' not in json.dumps(failed_export)
    assert outer_export['spans'][0]['events'][0]['status'] == 'cancelled'


@pytest.mark.anyio
async def test_background_tasks_cannot_change_a_closed_profile(app):
    # Arrange
    entered, finish = asyncio.Event(), asyncio.Event()

    @app.queries
    async def directory(query: Directory) -> dict[str, str]:
        entered.set()
        await finish.wait()
        return {}

    ex = app.finalize()()

    async def detached():
        await ex.fetch(Directory(ids={'a'}))
        await ex.fetch(Directory(ids={'b'}))

    with profile() as trace:
        task = asyncio.create_task(detached())
        await entered.wait()

    # Act
    finish.set()
    await task

    # Assert
    assert trace.spans == ()


def test_sync_endpoint_captures_worker_bridge_without_installing_an_observer(app):
    # Arrange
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

    # Act
    with TestClient(api) as client:
        response = client.get('/')

    # Assert
    assert response.status_code == 200
    assert response.json() == ['miss', 'hit']
