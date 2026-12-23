"""Compose query registrations and expose selected plans to FastAPI.

The adapter generates keyword-only dependencies. FastAPI owns their
resolution, caching, overrides and teardown for each request.
"""

from collections.abc import Callable
from collections.abc import Mapping
from functools import cache
from typing import TYPE_CHECKING
from typing import Annotated
from typing import Any
from typing import get_origin
from typing import overload
from weakref import WeakSet

from pydantic import BaseModel

from fastbff.core.compiler import select_queries
from fastbff.core.definitions import QueryAnnotation
from fastbff.core.inspection import QueryPlan
from fastbff.core.inspection import describe_plan
from fastbff.core.query import EntityQuery
from fastbff.core.query import Query
from fastbff.core.reflection import callable_hints
from fastbff.core.registry import QueryDecorator
from fastbff.core.registry import QueryRouter
from fastbff.events import Observer
from fastbff.events import check_observer
from fastbff.exceptions import QueryNotRegisteredError
from fastbff.execution.executor import QueryExecutor
from fastbff.execution.executor import SyncQueryExecutor
from fastbff.projection import Projection
from fastbff.projection import project_entry

if TYPE_CHECKING:
    from fastbff.integrations.fastapi import Providers

type Row = Mapping[str, Any] | BaseModel


class FastBFF:
    """Composition root for a fastbff application.

    Relation batches run in sequence by default. Set ``parallel=True`` only
    when all concurrently used dependencies support overlapping calls.
    Explicit concurrent calls to ``fetch`` are controlled by their caller.

    Register handlers using @app.queries or include_router. Supply
    executor_for(*queries) or sync_executor_for(*queries) to Depends on
    each endpoint. Include the roots of dynamic fetches. Relation queries
    are discovered automatically from the output models.

    For class-based injection, mount the full registry on each FastAPI
    host. Mount again after registering new handlers. Existing providers
    keep their original snapshot.

    on_event accepts a synchronous observer of query and relation events.
    """

    def __init__(self, *, parallel: bool = False, on_event: Observer | None = None) -> None:
        check_observer(on_event)
        self._on_event = on_event
        self._parallel = parallel
        self._router = QueryRouter()
        # Evaluating postponed Annotated expressions creates new Depends
        # objects. Keep the same declarations for every plan in this app.
        self._dependency_hints = cache(callable_hints)
        self._overrides: dict[Callable, Callable] = {}
        self._generated_overrides: dict[Callable, Callable] = {}
        self._mounted_apps: WeakSet[Any] = WeakSet()
        self._provide_query_executor: Callable | None = None
        self._finalized_for: int | None = None
        self._scoped: dict[frozenset[type[Query]], Providers] = {}
        self._projections: dict[tuple, Projection[Any, Any]] = {}

    @property
    def dependency_overrides(self) -> dict[Callable, Callable]:
        """Compatible with FastAPI's ``dependency_overrides_provider`` protocol.

        Direct edits are local until the next mount. Use :meth:`bind` to also
        update applications that have already been mounted.
        """
        return self._overrides

    @property
    def query_annotations(self) -> Mapping[type, QueryAnnotation]:
        """The ``query_type → QueryAnnotation`` index built by ``@queries`` registrations.

        Returned as a read-only ``MappingProxyType`` view over the live
        registry — callers can iterate and look up entries, but cannot mutate
        the index. New ``@queries`` registrations show up automatically because
        the view is live, not a snapshot.

        Use this view to construct standalone executors and test doubles.
        """
        return self._router.query_annotations

    @overload
    def queries(self, func_or_query_type: type[Query]) -> QueryDecorator: ...

    @overload
    def queries[F: Callable](self, func_or_query_type: F) -> F: ...

    def queries(self, func_or_query_type: Callable) -> Callable:
        """Register with @app.queries, or @app.queries(QueryType) for a parameterless handler."""
        return self._router.queries(func_or_query_type)

    @property
    def router(self) -> QueryRouter:
        """The app's underlying :class:`QueryRouter` (query storage)."""
        return self._router

    def bind(self, target: Any, factory: Callable[..., Any]) -> None:
        """Override a dependency here and on every mounted FastAPI application.

        Explicit overrides take precedence over generated executor providers.
        Changes apply to subsequent dependency resolution, not values already
        resolved by an in-flight request.
        """
        key = target.__origin__ if get_origin(target) is Annotated else target
        self._overrides[key] = factory
        for app in self._mounted_apps:
            app.dependency_overrides[key] = factory

    def get_annotation_by_query_type(self, query_type: type) -> QueryAnnotation:
        annotation = self.query_annotations.get(query_type)
        if annotation is not None:
            return annotation
        raise QueryNotRegisteredError(f'No @queries registered for query object {query_type}')

    def include_router(self, router: QueryRouter) -> None:
        """Merge *router*'s registrations into this app.

        Raises :class:`QueryRegistrationError` on duplicate registration of the
        same :class:`Query` subclass or query function, so copy-paste collisions
        cannot silently replace a previously registered handler.
        """
        self._router.include_router(router)

    def _providers_for(self, roots: frozenset[type[Query]]) -> 'Providers':
        from .integrations.fastapi import build_providers

        # Registrations are append-only. A successfully compiled closure
        # cannot change when unrelated handlers are added later.
        if roots not in self._scoped:
            selected = select_queries(self.query_annotations, roots)
            self._scoped[roots] = build_providers(
                selected, hints_for=self._dependency_hints, parallel=self._parallel, on_event=self._on_event
            )
        return self._scoped[roots]

    def explain(self, *queries: type[Query]) -> QueryPlan:
        """Inspect the provider's compiled graph without invoking its dependencies.

        Omit the roots to inspect the full registry. Calls made inside a
        handler or resolver with a QueryExecutor remain dynamic.
        """
        roots = frozenset(queries or (entry.query_type for entry in self.query_annotations.values()))
        if not roots:
            return QueryPlan((), (), self._parallel)
        return describe_plan(self._providers_for(roots).plan, roots)

    @overload
    def project[Q: Query[list[Any]], V: BaseModel](
        self,
        source: type[Q],
        *,
        into: type[V],
        via: tuple[type[EntityQuery], ...] = (),
        include: tuple[type[Query], ...] = (),
    ) -> Projection[Q, list[V]]: ...

    @overload
    def project[Q: Query[list[Any] | None], V: BaseModel](
        self,
        source: type[Q],
        *,
        into: type[V],
        via: tuple[type[EntityQuery], ...] = (),
        include: tuple[type[Query], ...] = (),
    ) -> Projection[Q, list[V] | None]: ...

    @overload
    def project[Q: Query[Row], V: BaseModel](
        self,
        source: type[Q],
        *,
        into: type[V],
        via: tuple[type[EntityQuery], ...] = (),
        include: tuple[type[Query], ...] = (),
    ) -> Projection[Q, V]: ...

    @overload
    def project[Q: Query[Row | None], V: BaseModel](
        self,
        source: type[Q],
        *,
        into: type[V],
        via: tuple[type[EntityQuery], ...] = (),
        include: tuple[type[Query], ...] = (),
    ) -> Projection[Q, V | None]: ...

    def project(
        self,
        source: type[Query],
        *,
        into: type[BaseModel],
        via: tuple[type[EntityQuery], ...] = (),
        include: tuple[type[Query], ...] = (),
    ) -> Projection[Any, Any]:
        """Compile a route-specific response from a raw mapping handler.

        Only the loaders in via participate in semantic ID discovery.
        Put dynamic fetch roots in include. Explicit Resolve markers
        take priority and do not need to be listed.
        """
        from .integrations.fastapi import build_providers

        roots = frozenset((source, *include))
        allowed = frozenset(via)
        key = source, into, roots, allowed
        if key not in self._projections:
            candidates = tuple(self.get_annotation_by_query_type(q) for q in dict.fromkeys(via))
            entry = project_entry(self.get_annotation_by_query_type(source), into, candidates)
            assert entry.view is not None
            selected = select_queries({**self.query_annotations, source: entry}, roots)
            providers = build_providers(
                selected, hints_for=self._dependency_hints, parallel=self._parallel, on_event=self._on_event
            )
            self._projections[key] = Projection(source, entry.view, providers, roots)
        return self._projections[key]

    def executor_for(self, *queries: type[Query]) -> Callable[..., QueryExecutor]:
        """Return a stable dependency for these queries and their Resolve targets.

        Use Depends(app.executor_for(FetchTeams)) directly on a FastAPI route.
        Include any query fetched dynamically by a handler or resolver as
        another argument. Declare all handlers in the graph before calling.
        """
        return self._providers_for(frozenset(queries)).provide

    def sync_executor_for(self, *queries: type[Query]) -> Callable[..., SyncQueryExecutor]:
        """Return the sync facade over the same scoped request executor."""
        return self._providers_for(frozenset(queries)).provide_sync

    def finalize(self) -> Callable:
        """Synthesize ``provide_query_executor`` from the current registrations.

        Idempotent — caches the result until a new handler is registered. Also
        installs default ``QueryExecutor`` and ``SyncQueryExecutor`` overrides
        in :attr:`dependency_overrides`, preserving explicit overrides. Mount
        again to install a rebuilt graph on an existing FastAPI application.
        """
        from .integrations.fastapi import build_provide_query_executor
        from .integrations.fastapi import provide_sync_query_executor

        if self._provide_query_executor is not None and self._finalized_for == self._router.revision:
            return self._provide_query_executor

        provide = build_provide_query_executor(
            self.query_annotations, hints_for=self._dependency_hints, parallel=self._parallel, on_event=self._on_event
        )
        self._provide_query_executor = provide
        self._finalized_for = self._router.revision
        generated: dict[Callable, Callable] = {
            QueryExecutor: provide,
            SyncQueryExecutor: provide_sync_query_executor,
        }
        for target, factory in generated.items():
            # Replace our previous defaults, never a user-supplied override
            # (including overrides written directly to dependency_overrides).
            if target not in self._overrides or self._overrides[target] is self._generated_overrides.get(target):
                self._overrides[target] = factory
        self._generated_overrides = generated
        return provide

    def mount(self, fastapi_app: Any) -> Callable:
        """Install the current graph and remember the app for future binds.

        Existing unrelated overrides and the FastAPI app's dictionary identity
        are preserved. For matching keys, fastbff's overrides win. Call again
        after adding handlers or routers to install the rebuilt graph.

        Returns the synthesized ``provide_query_executor`` callable so you can
        reference it directly on your endpoints if you don't want to rely on the
        ``QueryExecutor`` override.
        """
        provide = self.finalize()
        fastapi_app.dependency_overrides.update(self._overrides)
        self._mounted_apps.add(fastapi_app)
        return provide
