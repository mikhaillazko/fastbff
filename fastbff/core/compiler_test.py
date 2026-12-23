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
    binding_slots.clear()

    assert compiled_plan.bindings[_handler]['value'] == 'slot'


def test_compiled_queries_are_read_only(compiled_plan):
    with pytest.raises(TypeError):
        compiled_plan.queries[_Q] = None


def test_compiled_bindings_are_read_only(compiled_plan):
    with pytest.raises(TypeError):
        compiled_plan.bindings[_handler]['value'] = None


def test_compiled_query_annotations_are_frozen(compiled_plan):
    with pytest.raises(FrozenInstanceError):
        compiled_plan.queries[_Q].query_type = str


def test_compiled_plan_excludes_later_registrations(app, compiled_plan):
    class _Other(Query[str]):
        pass

    @app.queries(_Other)
    def get() -> str:
        return 'v'

    assert _Other not in compiled_plan.queries


def test_missing_dependency_fails_at_finalize(app):
    @app.queries
    def handler(q: _Q, service: str) -> int:
        return 0

    with pytest.raises(QueryRegistrationError, match='service'):
        app.finalize()


def test_unsupported_sync_facade_injection_fails_early(app):
    @app.queries
    async def handler(q: _Q, sync: SyncQueryExecutor) -> int:
        return 0

    with pytest.raises(QueryRegistrationError, match='SyncQueryExecutor'):
        app.finalize()


def test_resolver_must_accept_ids_as_first_argument(app):
    def bad(ex: QueryExecutor) -> dict[int, str]:
        return {}

    class DTO(BaseModel):
        name: Annotated[str, Resolve(resolver=bad)]

    class Get(Query[DTO]):
        pass

    @app.queries(Get)
    def get() -> dict:
        return {'name': 1}

    with pytest.raises(ResolveRegistrationError, match='bad'):
        app.finalize()


@pytest.mark.anyio
async def test_async_callable_instance_uses_bound_signature_and_runs_on_loop(app):
    class Handler:
        async def __call__(self, q: _Q, executor: QueryExecutor) -> int:
            self.loop = asyncio.get_running_loop()
            return 7

    handler = Handler()
    app.queries(handler)
    executor = app.finalize()()
    loop = asyncio.get_running_loop()

    result = await executor.fetch(_Q())

    assert result == 7
    assert handler.loop is loop


def test_generator_handler_is_rejected(app):
    @app.queries(_Q)
    def handler() -> int:
        yield 1

    with pytest.raises(QueryRegistrationError, match='generator'):
        app.finalize()


def test_async_generator_instance_is_rejected(app):
    class Handler:
        async def __call__(self, q: _Q) -> int:
            yield 1

    app.queries(Handler())

    with pytest.raises(QueryRegistrationError, match='generator'):
        app.finalize()
