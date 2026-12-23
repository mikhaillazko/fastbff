"""Contract checks for entity queries and their raw relation keys."""

import asyncio
from collections.abc import Iterable
from typing import Annotated

import pytest
from pydantic import BaseModel
from pydantic import Field
from pydantic import ValidationError
from pydantic import field_validator

from fastbff import EntityQuery
from fastbff import Query
from fastbff import QueryCycleError
from fastbff import QueryExecutor
from fastbff import QueryRegistrationError
from fastbff import Resolve
from fastbff import ResolveError
from fastbff import ResolveRegistrationError


class _Users(EntityQuery[int, str]):
    ids: frozenset[int]


def test_parameterless_entity_handler_is_rejected(app):
    async def handler() -> dict[int, str]:
        return {}

    with pytest.raises(QueryRegistrationError, match='requires a query parameter'):
        app.queries(_Users)(handler)


@pytest.mark.parametrize('bad_type', [int, str, set[str], tuple[int], dict[int, int]])
def test_invalid_entity_ids_are_rejected(app, bad_type):
    class Bad(EntityQuery[int, str]):
        ids: bad_type

    def handler(q: Bad) -> dict[int, str]:
        return {}

    with pytest.raises(QueryRegistrationError, match='ids field'):
        app.queries(handler)


def test_unknown_ids_field_is_ambiguous(app):
    class Bad(EntityQuery[int, str]):
        users: set[int]
        groups: set[int]

    def handler(q: Bad) -> dict[int, str]:
        return {}

    with pytest.raises(QueryRegistrationError, match='unambiguous'):
        app.queries(handler)


def test_direct_resolve_rejects_unsatisfied_required_fields(app):
    class Scoped(_Users):
        tenant: str

    class Team(BaseModel):
        name: Annotated[str, Resolve(Scoped)]

    class Get(Query[Team]):
        pass

    @app.queries
    def users(q: Scoped) -> dict[int, str]:
        return {}

    @app.queries(Get)
    def get() -> dict:
        return {'name': 1}

    with pytest.raises(ResolveRegistrationError, match='tenant'):
        app.finalize()


@pytest.mark.anyio
async def test_key_coercion_matches_scalar_and_one_shot_collection_with_duplicates(app):
    class Customers(EntityQuery[int, str]):
        customers: list[int] = Field(alias='customerIds')

    class Team(BaseModel):
        owner: Annotated[str | None, Resolve(Customers)]
        names: Annotated[list[str], Resolve(Customers)]

    class Get(Query[Team]):
        pass

    seen = []

    @app.queries
    async def users(q: Customers) -> dict[int, str]:
        seen.append(q.customers)
        return {key: str(key) for key in q.customers if key != 404}

    @app.queries(Get)
    async def get() -> dict:
        return {'owner': '7', 'names': iter(['8', '404', '7', 8, None])}

    executor = app.finalize()()

    result = await executor.fetch(Get())

    assert result == Team(owner='7', names=['8', '7', '8'])
    assert all(isinstance(batch, list) for batch in seen)
    assert [set(batch) for batch in seen] == [{7, 8, 404}]


@pytest.mark.anyio
async def test_changed_entity_keys_do_not_silently_disappear(app):
    class Transform(_Users):
        @field_validator('ids')
        @classmethod
        def transform(cls, values):
            return frozenset(v + 1 for v in values)

    class Team(BaseModel):
        name: Annotated[str | None, Resolve(Transform)]

    class Get(Query[Team]):
        pass

    @app.queries
    def users(q: Transform) -> dict[int, str]:
        return {}

    @app.queries(Get)
    async def get() -> dict:
        return {'name': 1}

    executor = app.finalize()()

    with pytest.raises(ResolveError, match='changed the collected ids'):
        await executor.fetch(Get())


@pytest.mark.anyio
async def test_handler_can_fetch_disjoint_ids_in_same_bucket(app):
    @app.queries
    async def users(q: _Users, executor: QueryExecutor) -> dict[int, str]:
        if 1 in q.ids:
            return {1: (await executor.fetch(_Users(ids={2})))[2]}
        return {2: 'two'}

    executor = app.finalize()()

    result = await asyncio.wait_for(executor.fetch(_Users(ids={1})), timeout=3)

    assert result == {1: 'two'}


@pytest.mark.anyio
async def test_recursive_overlapping_ids_fail_and_release_reservation(app):
    calls = 0

    @app.queries
    async def users(q: _Users, executor: QueryExecutor) -> dict[int, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return await executor.fetch(_Users(ids={2}))
        return {i: str(i) for i in q.ids}

    executor = app.finalize()()

    with pytest.raises(QueryCycleError):
        await asyncio.wait_for(executor.fetch(_Users(ids={1, 2})), timeout=3)
    retry = await executor.fetch(_Users(ids={2}))

    assert retry == {2: '2'}
    assert calls == 2


class _ByCode(EntityQuery[int, str], frozen=True):
    codes: Iterable[int]


@pytest.mark.anyio
async def test_iterable_entity_inputs_can_be_reused_across_executors(app):
    calls = []

    @app.queries
    async def lookup(query: _ByCode) -> dict[int, str]:
        calls.append(set(query.codes))
        return {key: str(key) for key in query.codes}

    query = _ByCode(codes=iter(['1', 2, '1']))
    codes = tuple(query.codes)
    provider = app.executor_for(_ByCode)
    executor = provider()

    results = [await ex.fetch(query) for ex in (executor, executor, provider())]

    assert codes == (1, 2, 1)
    assert results == [{1: '1', 2: '2'}] * 3
    assert calls == [{1, 2}, {1, 2}]


def test_invalid_iterable_entity_input_fails_at_construction():
    codes = iter(['invalid'])

    with pytest.raises(ValidationError):
        _ByCode(codes=codes)
