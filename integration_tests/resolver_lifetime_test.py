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

    with TestClient(_app(first, second)) as client:
        assert client.get('/').json() == [{'a': 1, 'b': 1}, {'a': 1, 'b': 2}]

    assert sessions[0] is sessions[1]
    assert events == ['first started', 'first done', 'second', 'closed']


def test_parallel_opt_in_lets_independent_batches_overlap():
    rendezvous = asyncio.Barrier(2)
    calls = []

    async def fetch(ids):
        calls.append(ids)
        await asyncio.wait_for(rendezvous.wait(), timeout=3)
        return {key: key for key in ids}

    with TestClient(_app(fetch, fetch, parallel=True)) as client:
        assert client.get('/').json() == [{'a': 1, 'b': 1}, {'a': 1, 'b': 2}]
    assert calls == [{1}, {1, 2}]
