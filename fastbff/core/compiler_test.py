"""Public registration failures and snapshot semantics of compiled providers."""

import asyncio
from dataclasses import FrozenInstanceError
from typing import Annotated

import pytest
from pydantic import BaseModel

from fastbff import Query
from fastbff import QueryExecutor
from fastbff import QueryRegistrationError
from fastbff import Resolve
from fastbff import ResolveRegistrationError
from fastbff import SyncQueryExecutor
from fastbff.core.compiler import compile_plan


class _Q(Query[int]):
    pass


def _handler(q: _Q, value: int) -> int:
    return value


@pytest.fixture()
def binding_slots():
    return {'value': 'slot'}


@pytest.fixture()
def compiled_plan(app, binding_slots):
    app.queries(_handler)
    return compile_plan(app.query_annotations, bindings_for=lambda fn: binding_slots, parallel=False)


def test_compiled_plan_copies_bindings(compiled_plan, binding_slots):
    # Arrange
    original_slot = binding_slots['value']

    # Act
    binding_slots.clear()

    # Assert
    assert compiled_plan.bindings[_handler]['value'] == original_slot


def test_compiled_queries_are_read_only(compiled_plan):
    # Arrange
    queries = compiled_plan.queries
    original = queries[_Q]

    # Act
    with pytest.raises(TypeError):
        queries[_Q] = None

    # Assert
    assert queries[_Q] is original


def test_compiled_bindings_are_read_only(compiled_plan):
    # Arrange
    bindings = compiled_plan.bindings[_handler]

    # Act
    with pytest.raises(TypeError):
        bindings['value'] = None

    # Assert
    assert bindings['value'] == 'slot'


def test_compiled_query_annotations_are_frozen(compiled_plan):
    # Arrange
    annotation = compiled_plan.queries[_Q]

    # Act
    with pytest.raises(FrozenInstanceError):
        annotation.query_type = str

    # Assert
    assert annotation.query_type is _Q


def test_compiled_plan_excludes_later_registrations(app, compiled_plan):
    # Arrange
    class _Other(Query[str]):
        pass

    # Act
    @app.queries(_Other)
    def get() -> str:
        return 'v'

    # Assert
    assert _Other not in compiled_plan.queries


def test_missing_dependency_fails_at_finalize(app):
    # Arrange
    @app.queries
    def handler(q: _Q, service: str) -> int:
        return 0

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.finalize()

    # Assert
    exc_info.match('service')


def test_unsupported_sync_facade_injection_fails_early(app):
    # Arrange
    @app.queries
    async def handler(q: _Q, sync: SyncQueryExecutor) -> int:
        return 0

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.finalize()

    # Assert
    exc_info.match('SyncQueryExecutor')


def test_resolver_must_accept_ids_as_first_argument(app):
    # Arrange
    def bad(ex: QueryExecutor) -> dict[int, str]:
        return {}

    class DTO(BaseModel):
        name: Annotated[str, Resolve(resolver=bad)]

    class Get(Query[DTO]):
        pass

    @app.queries(Get)
    def get() -> dict:
        return {'name': 1}

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        app.finalize()

    # Assert
    exc_info.match('bad')


@pytest.mark.anyio
async def test_async_callable_instance_uses_bound_signature_and_runs_on_loop(app):
    # Arrange
    class Handler:
        async def __call__(self, q: _Q, executor: QueryExecutor) -> int:
            self.loop = asyncio.get_running_loop()
            return 7

    handler = Handler()
    app.queries(handler)
    executor = app.finalize()()
    loop = asyncio.get_running_loop()

    # Act
    result = await executor.fetch(_Q())

    # Assert
    assert result == 7
    assert handler.loop is loop


def test_generator_handler_is_rejected(app):
    # Arrange
    @app.queries(_Q)
    def handler() -> int:
        yield 1

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.finalize()

    # Assert
    exc_info.match('generator')


def test_async_generator_instance_is_rejected(app):
    # Arrange
    class Handler:
        async def __call__(self, q: _Q) -> int:
            yield 1

    app.queries(Handler())

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.finalize()

    # Assert
    exc_info.match('generator')
