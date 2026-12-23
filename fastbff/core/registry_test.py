"""Tests for ``QueryRouter`` registration semantics and type checking."""

from dataclasses import dataclass
from inspect import signature
from typing import Annotated

import pytest
from fastapi import Depends

from fastbff import FastBFF
from fastbff import Query
from fastbff import QueryRouter
from fastbff.exceptions import QueryRegistrationError


@dataclass(frozen=True)
class _PlainResult:
    value: str


@dataclass(frozen=True)
class _Entity:
    value: str


class _FetchPlainQuery(Query[_PlainResult]):
    key: str


class _FetchAllEntities(Query[list[_Entity]]):
    pass


def test_query_type_registered_in_app(app) -> None:
    # Arrange
    @app.queries
    def fetch_plain(query_args: _FetchPlainQuery) -> _PlainResult:
        return _PlainResult(value=query_args.key)

    # Act
    annotation = app.get_annotation_by_query_type(_FetchPlainQuery)

    # Assert
    assert annotation is not None
    assert annotation.query_type is _FetchPlainQuery


def test_return_type_mismatch_raises(query_router) -> None:
    # Arrange
    def fetch_plain(query_args: _FetchPlainQuery) -> _Entity:
        return _Entity(value='wrong')

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        query_router.queries(fetch_plain)

    # Assert
    exc_info.match('return type.*does not match')


def test_parameterless_handler_bound_via_decorator_factory(app) -> None:
    # Arrange
    @app.queries(_FetchAllEntities)
    def fetch_all_entities() -> list[_Entity]:
        return [_Entity(value='a'), _Entity(value='b')]

    # Act
    annotation = app.get_annotation_by_query_type(_FetchAllEntities)

    # Assert
    assert annotation.query_type is _FetchAllEntities
    assert annotation.query_param_name is None


@pytest.fixture(params=[FastBFF, QueryRouter])
def registrar(request) -> FastBFF | QueryRouter:
    return request.param()


@pytest.fixture(params=['sync', 'async', 'dependencies_only'])
def handler_without_query(request):
    def fetch_all() -> list[_Entity]:
        return []

    async def fetch_all_async() -> list[_Entity]:
        return []

    def get_value() -> str:
        return 'value'

    def fetch_all_with_dependency(value: Annotated[str, Depends(get_value)]) -> list[_Entity]:
        return [_Entity(value=value)]

    return {
        'sync': fetch_all,
        'async': fetch_all_async,
        'dependencies_only': fetch_all_with_dependency,
    }[request.param]


def test_handler_without_query_type_reports_how_to_register_it(registrar, handler_without_query) -> None:
    # Arrange
    handler_name = handler_without_query.__name__

    # Act
    with pytest.raises(QueryRegistrationError) as error:
        registrar.queries(handler_without_query)

    # Assert
    error.match('no Query parameter')
    message = str(error.value)
    assert handler_name in message
    assert '@app.queries(QueryType)' in message
    assert '@router.queries(QueryType)' in message


def test_rejected_handler_can_be_registered_with_an_explicit_query_type(registrar, handler_without_query) -> None:
    # Arrange
    with pytest.raises(QueryRegistrationError):
        registrar.queries(handler_without_query)
    app = registrar if isinstance(registrar, FastBFF) else FastBFF()

    # Act
    registered = registrar.queries(_FetchAllEntities)(handler_without_query)
    if isinstance(registrar, QueryRouter):
        app.include_router(registrar)
    annotation = app.get_annotation_by_query_type(_FetchAllEntities)

    # Assert
    assert registered is handler_without_query
    assert annotation.original_func is handler_without_query
    assert annotation.query_param_name is None


@pytest.mark.anyio
async def test_parameterless_fetch_via_query_executor(app, query_executor) -> None:
    # Arrange
    @app.queries(_FetchAllEntities)
    def fetch_all_entities() -> list[_Entity]:
        return [_Entity(value='a'), _Entity(value='b')]

    # Act
    result = await query_executor.fetch(_FetchAllEntities())

    # Assert
    assert result == [_Entity(value='a'), _Entity(value='b')]


def test_explicit_query_type_mismatch_raises(query_router) -> None:
    # Arrange
    def mismatched(query_args: _FetchPlainQuery) -> _PlainResult:
        return _PlainResult(value=query_args.key)

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        query_router.queries(_FetchAllEntities)(mismatched)

    # Assert
    exc_info.match('explicit query type.*does not match')


def test_router_raises_on_duplicate_query_function(query_router) -> None:
    """Re-registering the same function as a query on a single router raises."""

    # Arrange
    def fetch_plain(query_args: _FetchPlainQuery) -> _PlainResult:
        return _PlainResult(value=query_args.key)

    query_router.queries(fetch_plain)

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        query_router.queries(fetch_plain)

    # Assert
    exc_info.match('Duplicate @queries registration')


def test_async_query_handler_registers(query_router) -> None:
    """`async def` handlers register fine — the executor awaits them at fetch time."""

    # Arrange
    async def fetch_plain(query_args: _FetchPlainQuery) -> _PlainResult:
        return _PlainResult(value=query_args.key)

    # Act
    query_router.queries(fetch_plain)

    # Assert
    assert query_router.query_annotations[_FetchPlainQuery].original_func is fetch_plain


@pytest.fixture()
def conflicting_handler(app):
    @app.queries(_FetchAllEntities)
    def fetch_all() -> list[_Entity]:
        return []

    def value() -> str:
        return 'v'

    def conflict(dep: Annotated[str, Depends(value)]) -> list[_Entity]:
        return [_Entity(dep)]

    return conflict


def test_rejected_handler_does_not_change_dependencies_or_provider(app, conflicting_handler):
    # Arrange
    provider = app.finalize()

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.queries(_FetchAllEntities)(conflicting_handler)
    current = app.finalize()

    # Assert
    exc_info.match('query type')
    assert current is provider
    assert not signature(current).parameters
    assert len(app.query_annotations) == 1


def test_rejected_handler_can_register_its_dependency_on_another_query(app, conflicting_handler):
    # Arrange
    class _Other(Query[list[_Entity]]):
        pass

    app.finalize()
    with pytest.raises(QueryRegistrationError, match='query type'):
        app.queries(_FetchAllEntities)(conflicting_handler)

    # Act
    app.queries(_Other)(conflicting_handler)
    provider = app.finalize()

    # Assert
    assert len(signature(provider).parameters) == 1


@pytest.fixture()
def conflicting_router(app, query_router):
    @app.queries(_FetchAllEntities)
    def original() -> list[_Entity]:
        return []

    @query_router.queries
    def fresh(q: _FetchPlainQuery) -> _PlainResult:
        return _PlainResult(q.key)

    @query_router.queries(_FetchAllEntities)
    def conflict() -> list[_Entity]:
        return []

    return query_router, fresh


def test_rejected_router_merge_is_atomic_even_when_last_item_conflicts(app, conflicting_router):
    # Arrange
    router, _ = conflicting_router
    view = app.query_annotations
    provider = app.finalize()

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.include_router(router)
    current = app.finalize()

    # Assert
    exc_info.match('query type')
    assert list(view) == [_FetchAllEntities]
    assert current is provider


def test_direct_registration_after_a_rejected_merge_invalidates_the_provider(app, conflicting_router):
    # Arrange
    router, fresh = conflicting_router
    view = app.query_annotations
    provider = app.finalize()
    with pytest.raises(QueryRegistrationError, match='query type'):
        app.include_router(router)

    # Act
    app.router.queries(fresh)
    current = app.finalize()

    # Assert
    assert _FetchPlainQuery in view
    assert current is not provider
