"""Invoke asynchronous callables directly and keep worker lifetimes bounded."""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from inspect import isawaitable
from inspect import iscoroutine
from inspect import iscoroutinefunction
from typing import Any

import anyio.to_thread
from anyio import CapacityLimiter
from anyio.lowlevel import RunVar

_workers = RunVar[CapacityLimiter]('fastbff_sync_workers')


def _worker_limiter() -> CapacityLimiter:
    """Share one bounded allowance per loop, independent of Starlette's workers."""
    limiter = _workers.get(None)
    if limiter is None:
        # A sync endpoint may hold the last default token while waiting for us.
        limiter = CapacityLimiter(40)
        _workers.set(limiter)
    return limiter


async def invoke(func: Callable, /, *args: Any, **kwargs: Any) -> Any:
    """Offload sync calls independently of endpoint capacity, without thread affinity."""
    if iscoroutinefunction(func) or iscoroutinefunction(func.__call__):
        return await func(*args, **kwargs)
    # TaskGroup uses native Task.cancel(), which can abandon an AnyIO
    # worker even with abandon_on_cancel=False. Join it before FastAPI
    # closes the dependencies it might still be using.
    worker = asyncio.create_task(
        anyio.to_thread.run_sync(partial(func, *args, **kwargs), limiter=_worker_limiter()),
    )
    try:
        result = await asyncio.shield(worker)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            while not worker.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(worker)
        abandoned = worker.result()  # propagate any failure during cleanup
        if iscoroutine(abandoned):
            abandoned.close()
        raise
    # A synchronous decorator may preserve an async handler's signature
    # and return its coroutine. Run that coroutine on the original loop.
    return await result if isawaitable(result) else result
