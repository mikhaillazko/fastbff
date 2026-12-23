"""Exercise both sides of the sync bridge with the default pool saturated."""

import asyncio
from typing import Annotated

import anyio.to_thread
import httpx
from fastapi import Depends
from fastapi import FastAPI

from fastbff import FastBFF
from fastbff import Query
from fastbff import SyncQueryExecutor


def test_sync_handler_can_run_while_endpoint_holds_last_token():
    app = FastBFF()
    api = FastAPI()

    class Number(Query[int]):
        pass

    @app.queries(Number)
    def get_number() -> int:
        return 42

    @api.get('/')
    def get(executor: Annotated[SyncQueryExecutor, Depends(SyncQueryExecutor)]):
        return executor.fetch(Number())

    app.mount(api)

    async def scenario():
        limiter = anyio.to_thread.current_default_thread_limiter()
        original = limiter.total_tokens
        transport = httpx.ASGITransport(app=api)
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            limiter.total_tokens = 1
            task = asyncio.create_task(client.get('/'))
            try:
                done, _ = await asyncio.wait({task}, timeout=3)
            finally:
                # A regression must release the blocked worker before failing.
                limiter.total_tokens = original
            response = await asyncio.wait_for(task, timeout=3)
            assert done, 'Sync endpoint waited for its own worker token'
            assert response.json() == 42

    asyncio.run(scenario())
