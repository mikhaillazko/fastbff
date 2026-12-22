"""Tests for ``QueryRouter`` registration semantics and type checking."""

import asyncio
from dataclasses import dataclass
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
    # Arrange & Act & Assert
    with pytest.raises(QueryRegistrationError, match='return type.*does not match'):

        @query_router.queries
        def fetch_plain(query_args: _FetchPlainQuery) -> _Entity:
            return _Entity(value='wrong')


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


@pytest.mark.parametrize('registrar_type', [FastBFF, QueryRouter])
@pytest.mark.parametrize('handler_kind', ['sync', 'async', 'dependencies_only'])
def test_handler_without_query_type_fails_registration_and_can_be_corrected(
    registrar_type: type[FastBFF] | type[QueryRouter],
    handler_kind: str,
) -> None:
    registrar = registrar_type()

    def fetch_all() -> list[_Entity]:
        return []

    async def fetch_all_async() -> list[_Entity]:
        return []

    def get_value() -> str:
        return 'value'

    def fetch_all_with_dependency(value: Annotated[str, Depends(get_value)]) -> list[_Entity]:
        return [_Entity(value=value)]

    handler = {
        'sync': fetch_all,
        'async': fetch_all_async,
        'dependencies_only': fetch_all_with_dependency,
    }[handler_kind]

    with pytest.raises(QueryRegistrationError, match='no Query parameter') as error:
        registrar.queries(handler)

    message = str(error.value)
    assert handler.__name__ in message
    assert '@app.queries(QueryType)' in message
    assert '@router.queries(QueryType)' in message

    # Failed registration must not leave a function behind that blocks retry.
    assert registrar.queries(_FetchAllEntities)(handler) is handler
    app = registrar if isinstance(registrar, FastBFF) else FastBFF()
    if isinstance(registrar, QueryRouter):
        app.include_router(registrar)
    annotation = app.get_annotation_by_query_type(_FetchAllEntities)
    assert annotation.original_func is handler
    assert annotation.query_param_name is None


def test_parameterless_fetch_via_query_executor(app, query_executor) -> None:
    # Arrange
    @app.queries(_FetchAllEntities)
    def fetch_all_entities() -> list[_Entity]:
        return [_Entity(value='a'), _Entity(value='b')]

    # Act
    result = asyncio.run(query_executor.fetch(_FetchAllEntities()))

    # Assert
    assert result == [_Entity(value='a'), _Entity(value='b')]


def test_explicit_query_type_mismatch_raises(query_router) -> None:
    # Arrange & Act & Assert
    with pytest.raises(QueryRegistrationError, match='explicit query type.*does not match'):

        @query_router.queries(_FetchAllEntities)
        def mismatched(query_args: _FetchPlainQuery) -> _PlainResult:
            return _PlainResult(value=query_args.key)


def test_router_raises_on_duplicate_query_function(query_router) -> None:
    """Re-registering the same function as a query on a single router raises."""

    # Arrange
    def fetch_plain(query_args: _FetchPlainQuery) -> _PlainResult:
        return _PlainResult(value=query_args.key)

    query_router.queries(fetch_plain)

    # Act & Assert
    with pytest.raises(QueryRegistrationError, match='Duplicate @queries registration'):
        query_router.queries(fetch_plain)


def test_async_query_handler_registers(query_router) -> None:
    """`async def` handlers register fine — the executor awaits them at fetch time."""

    @query_router.queries
    async def fetch_plain(query_args: _FetchPlainQuery) -> _PlainResult:
        return _PlainResult(value=query_args.key)

    assert query_router.query_annotations[_FetchPlainQuery].original_func is fetch_plain


def test_rejected_handler_does_not_change_dependencies_or_provider(app):
    from inspect import signature

    @app.queries(_FetchAllEntities)
    def fetch_all() -> list[_Entity]:
        return []

    provider = app.finalize()
    assert not signature(provider).parameters

    def value() -> str:
        return 'v'

    def conflict(dep: Annotated[str, Depends(value)]) -> list[_Entity]:
        return [_Entity(dep)]

    with pytest.raises(QueryRegistrationError, match='query type'):
        app.queries(_FetchAllEntities)(conflict)

    assert app.finalize() is provider
    assert len(app.query_annotations) == 1

    class Other(Query[list[_Entity]]):
        pass

    app.queries(Other)(conflict)
    assert len(signature(app.finalize()).parameters) == 1


def test_rejected_router_merge_is_atomic_even_when_last_item_conflicts(app, query_router):
    @app.queries(_FetchAllEntities)
    def original() -> list[_Entity]:
        return []

    @query_router.queries
    def fresh(q: _FetchPlainQuery) -> _PlainResult:
        return _PlainResult(q.key)

    @query_router.queries(_FetchAllEntities)
    def conflict() -> list[_Entity]:
        return []

    view = app.query_annotations
    provider = app.finalize()
    with pytest.raises(QueryRegistrationError, match='query type'):
        app.include_router(query_router)
    assert list(view) == [_FetchAllEntities]
    assert app.finalize() is provider

    # Direct registration through the app router must also invalidate the provider.
    app.router.queries(fresh)
    assert _FetchPlainQuery in view
    assert app.finalize() is not provider
