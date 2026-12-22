import asyncio
from collections.abc import Callable
from collections.abc import Mapping
from contextlib import suppress
from functools import partial
from inspect import iscoroutinefunction
from typing import Any
from typing import Self
from typing import cast

import anyio.from_thread
import anyio.to_thread
from anyio import CapacityLimiter
from anyio.lowlevel import RunVar

from fastbff.core.bindings import HandlerBindings
from fastbff.events import CacheLookup
from fastbff.events import Observer
from fastbff.events import QueryEvent
from fastbff.events import add_context
from fastbff.events import check_observer
from fastbff.events import observe
from fastbff.exceptions import QueryNotRegisteredError
from fastbff.exceptions import ResolveError
from fastbff.exceptions import ResolveRegistrationError
from fastbff.resolve import apply_render

from .query import Query
from .query_annotation import QueryAnnotation
from .query_cache import QueryCache

_workers = RunVar[CapacityLimiter]('fastbff_sync_workers')


def _worker_limiter() -> CapacityLimiter:
    """Share one bounded allowance per loop, independent of Starlette's workers."""
    limiter = _workers.get(None)
    if limiter is None:
        # A sync endpoint may hold the last default token while waiting for us.
        limiter = CapacityLimiter(40)
        _workers.set(limiter)
    return limiter


class QueryExecutor:
    """Per-request, **async-native** dispatcher.

    :meth:`fetch` is a coroutine. It dispatches typed query objects with
    automatic caching:

    - Call-level for plain ``Query[T]`` return types.
    - Entity-level for :class:`EntityQuery` — overlapping id sets share cached
      entries, only missing ids are fetched.

    Async handlers run **directly on the event loop**; sync handlers are
    offloaded to an anyio worker thread (:meth:`_call`), so a request-scoped
    resource is touched off-loop only while the sync handler runs. When a
    query's result model declares :class:`~fastbff.resolve.Resolve` fields,
    :meth:`fetch` runs the render pipeline (plan → batch fetch → merge).

    The executor also carries the resolved dependency map for every registered
    handler / resolver. Dependencies are resolved once per request by FastAPI
    and handed to :meth:`create`; dispatch is a dict lookup.

    ``__init__`` is intentionally parameterless so an endpoint can declare
    ``Annotated[QueryExecutor, Depends(QueryExecutor)]`` and FastAPI sees an
    empty signature; the mount-time override supplies the real instance. Build a
    populated executor with :meth:`create`. Sync endpoints inject
    :class:`SyncQueryExecutor` instead.
    """

    def __init__(self) -> None:
        self.parallel = False
        self.on_event: Observer | None = None
        self._query_annotations: Mapping[type, QueryAnnotation] = {}
        self._cache = QueryCache()
        self._resolved_deps: dict[str, Any] = {}
        self._handler_index: HandlerBindings = {}

    @classmethod
    def create(
        cls,
        query_annotations: Mapping[type, QueryAnnotation],
        *,
        resolved_deps: dict[str, Any] | None = None,
        handler_index: HandlerBindings | None = None,
        parallel: bool = False,
        on_event: Observer | None = None,
    ) -> Self:
        """Build a populated executor.

        This is the canonical constructor for both ``provide_query_executor``
        and tests. ``__init__`` stays parameterless so the class keeps an empty
        FastAPI-facing signature (see the class docstring).
        """
        check_observer(on_event)
        executor = cls()
        executor.on_event = on_event
        executor.parallel = parallel
        executor._query_annotations = query_annotations
        executor._resolved_deps = resolved_deps or {}
        executor._handler_index = handler_index or {}
        return executor

    def deps_for(self, func: Callable) -> dict[str, Any]:
        """Return the resolved kwargs map for *func* (handler or resolver).

        Any ``QueryExecutor``-typed parameter receives ``self``; other entries
        are looked up in the shared resolved-deps map produced by FastAPI.
        """
        per_func = self._handler_index.get(func)
        if not per_func:
            return {}
        out: dict[str, Any] = {}
        for arg_name, slot in per_func.items():
            if slot is None:
                out[arg_name] = self
            else:
                out[arg_name] = self._resolved_deps[slot]
        return out

    async def _call(self, func: Callable, /, *args: Any, **kwargs: Any) -> Any:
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
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            with anyio.CancelScope(shield=True):
                while not worker.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.shield(worker)
            worker.result()  # propagate any failure during cleanup
            raise

    async def fetch[T](self, query_obj: Query[T]) -> T:
        try:
            if self.on_event is None:
                return await self._dispatch(query_obj)
            lookup = CacheLookup()

            def completed(elapsed: float, error: type[BaseException] | None) -> QueryEvent:
                return QueryEvent(
                    elapsed, error, type(query_obj), lookup.cache, lookup.requested, lookup.missing, lookup.shared
                )

            with observe(self.on_event, completed):
                return await self._dispatch(query_obj, lookup)
        except Exception as exc:
            add_context(exc, f'While fetching {type(query_obj).__name__}.')
            raise

    async def _dispatch[T](self, query_obj: Query[T], lookup: CacheLookup | None = None) -> T:
        query_type = type(query_obj)
        annotation = self._query_annotations.get(query_type)
        if annotation is None:
            raise QueryNotRegisteredError(
                f'No @queries registered for query object {query_type} in this executor. '
                'For a scoped provider, include dynamically fetched queries in executor_for().',
            )

        handler = annotation.original_func
        extra_kwargs = self.deps_for(handler)
        query_param_name = annotation.query_param_name
        query_kwargs = {query_param_name: query_obj} if query_param_name is not None else {}

        async def validated_call(kwargs: dict[str, Any]) -> Any:
            result = await self._call(handler, **kwargs, **extra_kwargs)
            if annotation.render_target is not None:
                result = await apply_render(result, annotation.render_target, self)
            return annotation.output_adapter.validate_python(result)

        entity = annotation.entity
        if entity is not None:
            ids_field = entity.ids_field
            assert query_param_name is not None
            param_name = query_param_name
            ids = frozenset(getattr(query_obj, ids_field))
            bucket_key = self._cache.query_key(query_obj, ids_field)

            async def entity_fetcher(missing: frozenset[Any]) -> dict[Any, Any]:
                return await validated_call(
                    {param_name: query_obj.model_copy(update={ids_field: entity.container(missing)})}
                )

            result = await self._cache.get_or_fetch_entities(bucket_key, ids, entity_fetcher, lookup=lookup)
            return cast(T, result)

        cache_key = self._cache.query_key(query_obj)
        return await self._cache.get_or_call(cache_key, lambda: validated_call(query_kwargs), lookup=lookup)

    def key_normalizer(self, resolve: Any) -> Callable[[Any], Any]:
        """Resolve keys must have the same type at collection and substitution."""
        annotation = self._query_annotations.get(resolve.query_type)
        if annotation is not None and annotation.entity is not None:
            return annotation.entity.key_adapter.validate_python
        return lambda key: key

    async def resolve_ids(self, resolve: Any, ids: frozenset[Any]) -> dict[Any, Any]:
        """Fetch the ``dict[key, value]`` backing a :class:`~fastbff.resolve.Resolve` field.

        Called by the render pipeline in phase 2. For the resolver form, invoke
        the resolver with the id-set plus its injected deps; for the query form,
        construct and fetch the target :class:`EntityQuery`.
        """
        if resolve.resolver is not None:
            deps = self.deps_for(resolve.resolver)
            return await self._call(resolve.resolver, ids, **deps)

        query_type = resolve.query_type
        annotation = self._query_annotations.get(query_type)
        if annotation is None or annotation.entity is None:
            name = getattr(query_type, '__name__', query_type)
            raise ResolveRegistrationError(
                f'Resolve({name}) targets a query that is not a registered EntityQuery. '
                'A Resolve(QueryType) field must point at an EntityQuery so its ids field '
                'can be populated with the collected keys.',
            )
        entity = annotation.entity
        name = entity.ids_field
        query = annotation.query_type(**{entity.input_name: entity.container(ids)})
        if frozenset(getattr(query, name)) != ids:
            raise ResolveError(
                f'{query_type.__name__} changed the collected ids. Use a custom resolver for key transformations.',
            )
        return await self.fetch(query.model_copy(update={name: entity.container(ids)}))


class SyncQueryExecutor:
    """Sync facade over an async :class:`QueryExecutor` for **sync** endpoints.

    A sync FastAPI endpoint runs in a Starlette worker thread; :meth:`fetch`
    bridges the async executor onto the event loop via
    :func:`anyio.from_thread.run`. From there async handlers run loop-native and
    sync handlers are offloaded to worker threads, exactly as for an async
    endpoint. The cost is one loop round-trip per top-level ``fetch``.

    ``__init__`` is parameterless so ``Depends(SyncQueryExecutor)`` presents an
    empty FastAPI-facing signature; the mount-time override supplies the bound
    instance. Build one with :meth:`create`.
    """

    def __init__(self) -> None:
        self._inner: QueryExecutor | None = None

    @classmethod
    def create(cls, inner: QueryExecutor) -> Self:
        facade = cls()
        facade._inner = inner
        return facade

    def fetch[T](self, query_obj: Query[T]) -> T:
        if self._inner is None:
            raise RuntimeError(
                'SyncQueryExecutor is not bound to a QueryExecutor. Inject it with '
                'Annotated[SyncQueryExecutor, Depends(SyncQueryExecutor)] on a mounted app, '
                'or build one with SyncQueryExecutor.create(executor).',
            )
        return anyio.from_thread.run(self._inner.fetch, query_obj)
