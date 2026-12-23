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


def test_compiled_plan_freezes_queries_and_bindings(app):
    @app.queries
    def handler(q: _Q, value: int) -> int:
        return value

    slots = {'value': 'slot'}
    plan = compile_plan(app.query_annotations, bindings_for=lambda fn: slots, parallel=False)
    slots.clear()
    assert plan.bindings[handler]['value'] == 'slot'
    with pytest.raises(TypeError):
        plan.queries[_Q] = None
    with pytest.raises(TypeError):
        plan.bindings[handler]['value'] = None
    with pytest.raises(FrozenInstanceError):
        plan.queries[_Q].query_type = str

    class Other(Query[str]):
        pass

    @app.queries(Other)
    def get() -> str:
        return 'v'

    assert Other not in plan.queries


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


def test_async_callable_instance_uses_bound_signature_and_runs_on_loop(app):
    class Handler:
        async def __call__(self, q: _Q, executor: QueryExecutor) -> int:
            assert asyncio.get_running_loop()
            return 7

    app.queries(Handler())
    assert asyncio.run(app.finalize()().fetch(_Q())) == 7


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
