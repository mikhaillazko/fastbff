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


@pytest.mark.anyio
async def test_sync_decorator_preserving_an_async_signature_runs_body_on_loop(app):
    # Arrange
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

    executor = app.finalize()()
    loop = asyncio.get_running_loop()

    # Act
    first = await executor.fetch(Get())
    cached = await executor.fetch(Get())

    # Assert
    assert first.number == cached.number == 2
    assert loops == [loop, loop]


@pytest.mark.anyio
async def test_cancellation_closes_an_unstarted_coroutine_returned_by_worker():
    # Arrange
    started = threading.Event()
    release = threading.Event()
    calls = []

    def make_coroutine():
        started.set()
        if not release.wait(3):
            raise TimeoutError('Worker was never released')
        calls.append(asyncio.sleep(0))
        return calls[0]

    # Act
    async with asyncio.timeout(3):
        task = asyncio.create_task(invoke(make_coroutine))
        while not started.is_set():
            await asyncio.sleep(0.001)

        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    # Assert
    assert getcoroutinestate(calls[0]) == CORO_CLOSED


@pytest.mark.anyio
async def test_malformed_batch_fails_with_the_field_name(app):
    # Arrange
    async def resolver(ids):
        return ['not keyed']

    class View(BaseModel):
        names: Annotated[list[str], Resolve(resolver=resolver)]

    class Get(Query[View]):
        pass

    @app.queries(Get)
    async def get() -> dict:
        return {'names': [1]}

    executor = app.finalize()()

    # Act
    with pytest.raises(ResolveError) as exc_info:
        await executor.fetch(Get())

    # Assert
    exc_info.match('names.*mapping')
