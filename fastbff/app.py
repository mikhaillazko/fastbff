"""Top-level :class:`FastBFF` app — owns query registrations and plugs into a
user-owned FastAPI application via :meth:`FastBFF.mount`.

DI uses FastAPI's own ``solve_dependencies``: at finalize time fastbff
synthesizes a ``provide_query_executor`` factory whose signature declares the
union of every handler's and resolver's ``Annotated[..., Depends(...)]`` params
as keyword-only parameters. FastAPI resolves that graph once per request and
hands the resolved values to the :class:`QueryExecutor`. A second override
provides the :class:`SyncQueryExecutor` facade for sync endpoints.
"""

from collections.abc import Callable
from collections.abc import Mapping
from functools import partial
from typing import Annotated
from typing import Any
from typing import get_origin
from typing import overload
from weakref import WeakSet

from .di import build_provide_query_executor
from .di import build_provide_sync_query_executor
from .di import collect_dep_specs
from .exceptions import QueryNotRegisteredError
from .exceptions import ResolveRegistrationError
from .query_executor.query import Query
from .query_executor.query_annotation import QueryAnnotation
from .query_executor.query_executor import QueryExecutor
from .query_executor.query_executor import SyncQueryExecutor
from .resolve import iter_resolves
from .router import QueryDecorator
from .router import QueryRouter


class FastBFF:
    """Composition root for a fastbff application.

    Relation batches run in sequence by default. Set ``parallel=True`` only
    when all concurrently used dependencies support overlapping calls.
    Explicit concurrent calls to ``fetch`` are controlled by their caller.

    Wiring is two-phase:

    1. Register handlers with ``@app.queries`` (or merge a :class:`QueryRouter`
       via :meth:`include_router`).
    2. Call :meth:`finalize` (implicitly via :meth:`mount`) to synthesize the
       ``provide_query_executor`` factory from the union of all registered query
       and discovered resolver deps. Re-finalize is supported; the factory is
       rebuilt if new handlers were added. Mount again on each FastAPI app
       to install the new graph; existing providers keep their old snapshot.

    Async endpoints declare ``Annotated[QueryExecutor, Depends(QueryExecutor)]``
    and ``await query_executor.fetch(...)``; sync endpoints declare
    ``Annotated[SyncQueryExecutor, Depends(SyncQueryExecutor)]`` and
    ``sync_query_executor.fetch(...)``. :meth:`mount` registers the overrides
    for both in ``fastapi_app.dependency_overrides``.
    """

    def __init__(self, *, parallel: bool = False) -> None:
        self._parallel = parallel
        self._router = QueryRouter()
        self._overrides: dict[Callable, Callable] = {}
        self._generated_overrides: dict[Callable, Callable] = {}
        self._mounted_apps: WeakSet[Any] = WeakSet()
        self._provide_query_executor: Callable | None = None
        self._finalized_for: int | None = None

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

    def _discover_resolvers(self) -> list[Callable]:
        """Collect resolver functions referenced by ``Resolve(resolver=...)`` fields.

        Walks the response model of every query that needs rendering (recursing
        into nested models) so a resolver's ``Depends(...)`` params join the DI
        union without a second decorator.
        """
        resolvers: list[Callable] = []
        seen: set[Callable] = set()
        for annotation in self.query_annotations.values():
            target = annotation.render_target
            if target is None:
                continue
            _, model = target
            for resolve in iter_resolves(model):
                if resolve.resolver is not None and resolve.resolver not in seen:
                    seen.add(resolve.resolver)
                    resolvers.append(resolve.resolver)
        return resolvers

    def _validate_resolve_targets(self) -> None:
        """Each ``Resolve(QueryType)`` must point at a registered :class:`EntityQuery`.

        Surfaces at composition time what would otherwise be a request-time
        error, matching the project rule that declaration mistakes blow up at
        registration.
        """
        for annotation in self.query_annotations.values():
            target = annotation.render_target
            if target is None:
                continue
            _, model = target
            for resolve in iter_resolves(model):
                query_type = resolve.query_type
                if query_type is None:
                    continue
                registered = self.query_annotations.get(query_type)
                if registered is None or not registered.is_entity:
                    name = getattr(query_type, '__name__', query_type)
                    raise ResolveRegistrationError(
                        f'Resolve({name}) targets a query that is not a registered EntityQuery. '
                        'Register it with @app.queries (or @router.queries) as an EntityQuery '
                        'before mounting.',
                    )

                required = [
                    name
                    for name, info in query_type.model_fields.items()
                    if name != registered.ids_field and info.is_required()
                ]
                if required:
                    raise ResolveRegistrationError(
                        f'Resolve({query_type.__name__}) cannot supply required fields {required}. '
                        'Use Resolve(resolver=...) to provide them.',
                    )

    def finalize(self) -> Callable:
        """Synthesize ``provide_query_executor`` from the current registrations.

        Idempotent — caches the result until a new handler is registered. Also
        installs default ``QueryExecutor`` and ``SyncQueryExecutor`` overrides
        in :attr:`dependency_overrides`, preserving explicit overrides. Mount
        again to install a rebuilt graph on an existing FastAPI application.
        """
        if self._provide_query_executor is not None and self._finalized_for == self._router.revision:
            return self._provide_query_executor

        handlers = [entry.original_func for entry in self.query_annotations.values()]
        handlers.extend(self._discover_resolvers())
        self._validate_resolve_targets()
        for annotation in self.query_annotations.values():
            _ = annotation.output_adapter

        specs, handler_index = collect_dep_specs(
            handlers,
            query_executor_type=QueryExecutor,
        )
        query_annotations = dict(self.query_annotations)
        provide = build_provide_query_executor(
            specs=specs,
            handler_index=handler_index,
            query_annotations_factory=lambda: query_annotations,
            query_executor_factory=partial(QueryExecutor.create, parallel=self._parallel),
        )
        self._provide_query_executor = provide
        self._finalized_for = self._router.revision
        generated: dict[Callable, Callable] = {
            QueryExecutor: provide,
            SyncQueryExecutor: build_provide_sync_query_executor(
                query_executor_type=QueryExecutor,
                sync_factory=SyncQueryExecutor.create,
            ),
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
