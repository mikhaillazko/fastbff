from collections.abc import Callable
from collections.abc import Mapping
from itertools import batched
from typing import Any
from typing import Self

import anyio.from_thread

from fastbff.composition.plan import Resolve
from fastbff.composition.projection import View
from fastbff.composition.renderer import apply_render
from fastbff.core.bindings import HandlerBindings
from fastbff.core.definitions import QueryAnnotation
from fastbff.core.query import Query
from fastbff.events import CacheLookup
from fastbff.events import Observer
from fastbff.events import QueryEvent
from fastbff.events import add_context
from fastbff.events import check_observer
from fastbff.exceptions import QueryNotRegisteredError
from fastbff.exceptions import ResolveError
from fastbff.exceptions import ResolveRegistrationError
from fastbff.execution.cache import QueryCache
from fastbff.profiling import observe
from fastbff.profiling import profiling

from .invocation import invoke


class QueryExecutor:
    """Per-request, **async-native** dispatcher.

    :meth:`fetch` is a coroutine. It dispatches typed query objects with
    automatic caching:

    - Call-level for plain ``Query[T]`` return types.
    - Entity-level for :class:`EntityQuery` — overlapping id sets share cached
      entries, only missing ids are fetched.

    Async handlers run on the event loop. Sync handlers run on AnyIO
    workers with separate capacity and no thread-affinity guarantee.
    Relation fields run in sequence unless parallel=True is requested.
    The declared output is validated before it enters the cache.

    A FastAPI provider supplies the resolved dependencies for the selected
    handler and resolver graph. Use Depends(app.executor_for(QueryType))
    to make these dependencies visible when declaring a route.

    The constructor stays parameterless for class-based injection through
    FastBFF.mount. Use create() for standalone execution. Sync endpoints
    inject SyncQueryExecutor instead.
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

    async def fetch[T](self, query_obj: Query[T]) -> T:
        return await self._execute(query_obj, None)

    async def _execute(self, query_obj: Query, view: View | None) -> Any:
        try:
            if self.on_event is None and not profiling():
                return await self._dispatch(query_obj, view)
            lookup = CacheLookup()

            def completed(elapsed: float, error: type[BaseException] | None) -> tuple[QueryEvent]:
                return (
                    QueryEvent(
                        elapsed,
                        error,
                        type(query_obj),
                        lookup.cache,
                        lookup.requested,
                        lookup.missing,
                        lookup.shared,
                        lookup.handler_calls,
                        view.model if view else None,
                    ),
                )

            with observe(self.on_event, completed):
                return await self._dispatch(query_obj, view, lookup)
        except Exception as exc:
            add_context(exc, f'While fetching {type(query_obj).__name__}.')
            raise

    async def _dispatch(self, query_obj: Query, view: View | None, lookup: CacheLookup | None = None) -> Any:
        annotation = self._query_annotations.get(type(query_obj))
        if annotation is None:
            raise QueryNotRegisteredError(
                f'No @queries registered for query object {type(query_obj)} in this executor. '
                'For a scoped provider, include dynamically fetched queries in executor_for().',
            )
        if annotation.view is not view:
            raise QueryNotRegisteredError(
                f'{type(query_obj).__name__} requires the matching projection and provider. '
                'Use view.fetch(executor, query) with Depends(view.provider).'
            )
        handler = annotation.original_func
        extra_kwargs = self.deps_for(handler)
        if annotation.selection_param_name is not None:
            extra_kwargs[annotation.selection_param_name] = annotation.selection
        query_param_name = annotation.query_param_name
        query_kwargs = {query_param_name: query_obj} if query_param_name is not None else {}

        async def validated_call(kwargs: dict[str, Any]) -> Any:
            if lookup is not None:
                lookup.handler_calls += 1
            result = await invoke(handler, **kwargs, **extra_kwargs)
            if view is not None:
                result = view.select(result)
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

            async def load_batch(missing: frozenset[Any]) -> dict[Any, Any]:
                return await validated_call(
                    {param_name: query_obj.model_copy(update={ids_field: entity.container(missing)})}
                )

            async def entity_fetcher(missing: frozenset[Any]) -> dict[Any, Any]:
                limit = entity.max_batch_size
                if limit is None or len(missing) <= limit:
                    return await load_batch(missing)
                # Reserve the whole miss once and publish only after every chunk
                # validates. A backend can return extra rows from a different chunk.
                combined = {}
                for chunk in batched(missing, limit):
                    loaded = await load_batch(frozenset(chunk))
                    combined.update((key, loaded[key]) for key in chunk if key in loaded)
                return combined

            return await self._cache.get_or_fetch_entities(bucket_key, ids, entity_fetcher, lookup=lookup)

        cache_key = self._cache.query_key(query_obj)
        return await self._cache.get_or_call(cache_key, lambda: validated_call(query_kwargs), lookup=lookup)

    def key_normalizer(self, resolve: Resolve) -> Callable[[Any], Any]:
        """Resolve keys must have the same type at collection and substitution."""
        if resolve.query_type is None:
            return lambda key: key
        annotation = self._query_annotations.get(resolve.query_type)
        if annotation is not None and annotation.entity is not None:
            return annotation.entity.key_adapter.validate_python
        return lambda key: key

    async def resolve_ids(self, resolve: Resolve, ids: frozenset[Any]) -> dict[Any, Any]:
        """Fetch the ``dict[key, value]`` backing a :class:`~fastbff.Resolve` field.

        Called by the render pipeline in phase 2. For the resolver form, invoke
        the resolver with the id-set plus its injected deps; for the query form,
        construct and fetch the target :class:`EntityQuery`.
        """
        if resolve.resolver is not None:
            deps = self.deps_for(resolve.resolver)
            return await invoke(resolve.resolver, ids, **deps)

        query_type = resolve.query_type
        assert query_type is not None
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

    def _execute(self, query_obj: Query, view: View) -> Any:
        if self._inner is None:
            raise RuntimeError('SyncQueryExecutor is not bound to a QueryExecutor.')
        return anyio.from_thread.run(self._inner._execute, query_obj, view)
