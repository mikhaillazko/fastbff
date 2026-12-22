"""Carrier for pending query registrations.

A :class:`QueryRouter` gathers query handlers with their type metadata. When
the router is merged into a :class:`FastBFF` app via
:meth:`FastBFF.include_router`, its registrations join the union of handlers
scanned by :meth:`FastBFF.finalize` to synthesize the ``provide_query_executor``
factory.

Resolvers are not registered here — they are discovered from the ``Resolve``
fields of the response models a query returns, so a resolver's ``Depends(...)``
params are collected without a second decorator.
"""

from collections.abc import Callable
from collections.abc import Mapping
from types import MappingProxyType
from typing import Protocol
from typing import overload

from .exceptions import QueryRegistrationError
from .query_executor.query import Query
from .query_executor.query_annotation import QueryAnnotation
from .query_executor.query_annotation import _is_query_subclass


class QueryDecorator(Protocol):
    def __call__[F: Callable](self, func: F, /) -> F: ...


class QueryRouter:
    """A bundle of query registrations not yet attached to an app.

    Use ``@router.queries`` exactly like the decorator on a :class:`FastBFF`
    app. Pass the router to :meth:`FastBFF.include_router` to merge its
    registrations into the app::

        router = QueryRouter()

        @router.queries
        def fetch_users(query: FetchUsers, session: DBSession) -> dict[int, UserDTO]: ...

        app = FastBFF()
        app.include_router(router)
    """

    def __init__(self) -> None:
        self._entries: dict[type, QueryAnnotation] = {}
        self._functions: set[Callable] = set()
        self._revision = 0

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def query_annotations(self) -> Mapping[type, QueryAnnotation]:
        return MappingProxyType(self._entries)

    @overload
    def queries(self, func_or_query_type: type[Query]) -> QueryDecorator: ...

    @overload
    def queries[F: Callable](self, func_or_query_type: F) -> F: ...

    def queries(self, func_or_query_type: Callable) -> Callable:
        """Register *func* as a ``@queries`` handler on this router.

        Supports two forms::

            @router.queries
            def fetch_users(query: FetchUsers) -> dict[int, UserDTO]: ...

            @router.queries(FetchAllUsers)
            def fetch_all_users() -> list[UserDTO]: ...

        The second form binds *func* to an explicit ``Query`` subclass for
        parameterless handlers whose query type cannot be inferred from the
        signature.
        """
        if _is_query_subclass(func_or_query_type):

            def decorator[F: Callable](func: F) -> F:
                self._add(QueryAnnotation.from_handler(func, explicit_query_type=func_or_query_type))
                return func

            return decorator
        self._add(QueryAnnotation.from_handler(func_or_query_type))
        return func_or_query_type

    def _add(self, annotation: QueryAnnotation) -> None:
        self._merge({annotation.query_type: annotation})

    def include_router(self, router: 'QueryRouter') -> None:
        """Check the complete bundle before publishing any of it."""
        self._merge(router.query_annotations)

    def _merge(self, entries: Mapping[type, QueryAnnotation]) -> None:
        if not entries:
            return
        for query_type, annotation in entries.items():
            func = annotation.original_func
            if func in self._functions:
                name = getattr(func, '__name__', type(func).__name__)
                raise QueryRegistrationError(f'Duplicate @queries registration for function {name!r}.')
            if query_type in self._entries:
                raise QueryRegistrationError(
                    f'Duplicate @queries registration for query type {query_type.__name__!r}.',
                )
        self._entries.update(entries)
        self._functions.update(entry.original_func for entry in entries.values())
        self._revision += 1
