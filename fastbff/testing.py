from collections.abc import Mapping
from typing import Any
from typing import Self

from fastbff.composition.projection import View
from fastbff.core.bindings import HandlerBindings
from fastbff.core.definitions import QueryAnnotation
from fastbff.core.query import Query
from fastbff.events import Observer
from fastbff.exceptions import UnstubbedQueryError
from fastbff.execution.cache import MISSING
from fastbff.execution.cache import QueryCache
from fastbff.execution.executor import QueryExecutor
from fastbff.projection import Projection


class QueryExecutorMock(QueryExecutor):
    """Test double. Stub per-query return values with :meth:`stub_query`;
    pass ``strict=True`` to reject any unstubbed query before dispatch.
    By default, unstubbed queries fall through to the real executor.

    Build one with :meth:`QueryExecutor.create`, e.g.
    ``QueryExecutorMock.create(query_annotations=app.query_annotations)``.
    Stubs are honoured by both direct ``await mock.fetch(...)`` calls and by
    the render pipeline (a ``Resolve(FetchUsers)`` field fetches through the
    same override), so a stubbed :class:`EntityQuery` short-circuits its handler.
    """

    def __init__(self, *, strict: bool = False) -> None:
        super().__init__()
        self.strict = strict
        self._query_stubs: dict[tuple[type, View | None], Any] = {}

    @classmethod
    def create(
        cls,
        query_annotations: Mapping[type, QueryAnnotation],
        *,
        resolved_deps: dict[str, Any] | None = None,
        handler_index: HandlerBindings | None = None,
        parallel: bool = False,
        on_event: Observer | None = None,
        strict: bool = False,
    ) -> Self:
        mock = super().create(
            query_annotations,
            resolved_deps=resolved_deps,
            handler_index=handler_index,
            parallel=parallel,
            on_event=on_event,
        )
        mock.strict = strict
        return mock

    def stub_query[T](self, query_type: type[Query[T]], return_value: T) -> None:
        """Replace a stub between fetches, invalidating rendered parents too."""
        self._query_stubs[query_type, None] = return_value
        self._cache = QueryCache()

    def stub_projection[Q: Query, T](self, projection: Projection[Q, T], return_value: T) -> None:
        """Validate a complete result for one source and view without invoking loaders."""
        result = projection._output_adapter.validate_python(return_value)
        self._query_stubs[projection.source, projection._view] = result
        self._cache = QueryCache()

    async def _execute(self, query_obj: Query, view: View | None) -> Any:
        result = self._query_stubs.get((type(query_obj), view), MISSING)
        if result is not MISSING:
            return result
        if self.strict:
            if view is not None:
                raise UnstubbedQueryError(f'No stub for {view.model.__name__}. Call stub_projection() before fetch().')
            raise UnstubbedQueryError(f'No stub for {type(query_obj).__name__}. Call stub_query() before fetch().')
        return await super()._execute(query_obj, view)

    def reset_mock(self) -> None:
        """Clear stubs and both result caches between scenarios. Keep strictness."""
        self._query_stubs.clear()
        self._cache = QueryCache()
