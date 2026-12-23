"""Invocation contracts that Python signature inspection alone cannot enforce."""

import asyncio
import threading
from functools import wraps
from inspect import CORO_CLOSED
from inspect import getcoroutinestate
from typing import Annotated

import pytest
from pydantic import BaseModel

from fastbff import Query
from fastbff import Resolve
from fastbff import ResolveError
from fastbff.execution.invocation import invoke


def _wrapped(handler):
    @wraps(handler)
    def wrapper(*args, **kwargs):
        return handler(*args, **kwargs)

    return wrapper


def test_sync_decorator_preserving_an_async_signature_runs_body_on_loop(app):
    loops = []

    @_wrapped
    async def resolve(ids):
        loops.append(asyncio.get_running_loop())
        return {key: key + 1 for key in ids}

    class View(BaseModel):
        number: Annotated[int, Resolve(resolver=resolve)]

    class Get(Query[View]):
        pass

    @app.queries(Get)
    @_wrapped
    async def get() -> dict:
        loops.append(asyncio.get_running_loop())
        return {'number': 1}

    async def run():
        ex = app.finalize()()
        assert (await ex.fetch(Get())).number == 2
        assert (await ex.fetch(Get())).number == 2
        assert loops == [asyncio.get_running_loop()] * 2

    asyncio.run(run())


def test_cancellation_closes_an_unstarted_coroutine_returned_by_worker():
    started = threading.Event()
    release = threading.Event()
    calls = []

    def make_coroutine():
        started.set()
        assert release.wait(3)
        calls.append(asyncio.sleep(0))
        return calls[0]

    async def run():
        async with asyncio.timeout(3):
            task = asyncio.create_task(invoke(make_coroutine))
            while not started.is_set():
                await asyncio.sleep(0.001)
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert getcoroutinestate(calls[0]) == CORO_CLOSED

    asyncio.run(run())


def test_malformed_batch_fails_with_the_field_name(app):
    async def resolver(ids):
        return ['not keyed']

    class View(BaseModel):
        names: Annotated[list[str], Resolve(resolver=resolver)]

    class Get(Query[View]):
        pass

    @app.queries(Get)
    async def get() -> dict:
        return {'names': [1]}

    with pytest.raises(ResolveError, match='names.*mapping'):
        asyncio.run(app.finalize()().fetch(Get()))
