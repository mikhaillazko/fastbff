import asyncio
from itertools import product
from typing import Annotated

import pytest
from pydantic import BaseModel
from pydantic import Field
from pydantic import ValidationError

from fastbff import EntityQuery
from fastbff import FastBFF
from fastbff import Query
from fastbff import QueryEvent
from fastbff import QueryRegistrationError
from fastbff import Resolve
from fastbff import ResolveEvent


class _Users(EntityQuery[int, str]):
    ids: frozenset[int]


class _Card(BaseModel):
    owner: Annotated[str | None, Resolve(_Users)] = Field(validation_alias='owner_id')
    reviewer: Annotated[str | None, Resolve(_Users)] = None


class _Cards(Query[list[_Card]]):
    pass


@pytest.fixture()
def card_page(app):
    rows = []
    calls = []

    @app.queries
    async def users(q: _Users) -> dict[int, str]:
        calls.append(q.ids)
        return {key: str(key) for key in q.ids if key != 30}

    @app.queries(_Cards)
    async def cards() -> list[dict]:
        return rows

    return rows, calls


def test_explain_groups_owner_and_reviewer_in_one_batch(app, card_page):
    # Arrange
    _, calls = card_page
    app.executor_for(_Cards)

    # Act
    plan = app.explain(_Cards)

    # Assert
    assert 'batch owner, reviewer' in str(plan)
    assert calls == []


@pytest.mark.parametrize('size', range(4))
@pytest.mark.anyio
async def test_exhaustive_small_pages_match_per_key_lookups_and_use_one_batch(app, card_page, size):
    # Arrange
    rows, calls = card_page
    provider = app.executor_for(_Cards)
    names = {10: '10', 20: '20'}

    for keys in product((10, 20, 30), repeat=size * 2):
        rows[:] = [{'owner_id': a, 'reviewer': b} for a, b in zip(keys[::2], keys[1::2], strict=True)]
        expected = [(names.get(row['owner_id']), names.get(row['reviewer'])) for row in rows]
        calls.clear()
        executor = provider()

        # Act
        result = await executor.fetch(_Cards())

        # Assert
        assert [(r.owner, r.reviewer) for r in result] == expected
        assert calls == ([frozenset(keys)] if keys else [])
        assert all(isinstance(row['owner_id'], int) for row in rows)


@pytest.mark.parametrize('parallel', [False, True])
@pytest.mark.anyio
async def test_batches_report_each_field_and_respect_negative_cache_entries(parallel):
    # Arrange
    events = []
    app = FastBFF(parallel=parallel, on_event=events.append)
    calls = []

    @app.queries
    async def users(q: _Users) -> dict[int, str]:
        calls.append(q.ids)
        return {key: str(key) for key in q.ids if key != 30}

    @app.queries(_Cards)
    async def cards() -> list[dict]:
        return [{'owner_id': 10}, {'owner_id': 20, 'reviewer': 30}, {'owner_id': 20, 'reviewer': 20}]

    executor = app.executor_for(_Cards)()
    await executor.fetch(_Users(ids={30}))

    # Act
    rows = await executor.fetch(_Cards())

    # Assert
    assert [(r.owner, r.reviewer) for r in rows] == [('10', None), ('20', None), ('20', '20')]
    assert 'reviewer' not in rows[0].model_fields_set
    assert 'reviewer' in rows[1].model_fields_set
    assert calls == [{30}, {10, 20}]
    assert [(e.field, e.batch_size) for e in events if isinstance(e, ResolveEvent)] == [('owner', 2), ('reviewer', 2)]
    batch = next(e for e in events if isinstance(e, QueryEvent) and e.cache == 'partial')
    assert (batch.requested, batch.missing) == (3, 2)


@pytest.mark.parametrize('reason', ['extra', 'limit', 'disabled'])
@pytest.mark.anyio
async def test_independent_inputs_constrained_collections_and_opt_out_stay_separate(app, reason):
    # Arrange
    class Scoped(_Users):
        context: str = 'local'

    class Bounded(_Users):
        ids: frozenset[int] = Field(max_length=1)

    class Separate(_Users):
        batch_fields = False

    target = {'extra': Scoped, 'limit': Bounded, 'disabled': Separate}[reason]

    class Pair(BaseModel):
        a: Annotated[str, Resolve(target)]
        b: Annotated[str, Resolve(target)]

    class Read(Query[Pair]):
        pass

    calls = []

    @app.queries
    async def users(q: target) -> dict[int, str]:
        calls.append(q.ids)
        return {key: str(key) for key in q.ids}

    @app.queries(Read)
    async def read() -> dict:
        return {'a': 1, 'b': 2}

    executor = app.executor_for(Read)()

    # Act
    result = await executor.fetch(Read())

    # Assert
    assert result == Pair(a='1', b='2')
    assert calls == [{1}, {2}]


@pytest.mark.anyio
async def test_sibling_keys_cannot_satisfy_another_fields_minimum_length(app):
    # Arrange
    class _Minimum(_Users):
        ids: frozenset[int] = Field(min_length=2)

    class _Pair(BaseModel):
        a: Annotated[str, Resolve(_Minimum)]
        b: Annotated[str, Resolve(_Minimum)]

    class _Read(Query[_Pair]):
        pass

    @app.queries
    async def users(q: _Minimum) -> dict[int, str]:
        raise AssertionError('The individual field must validate before loading.')

    @app.queries(_Read)
    async def read() -> dict:
        return {'a': 1, 'b': 2}

    executor = app.executor_for(_Read)()

    # Act
    with pytest.raises(ValidationError) as error:
        await executor.fetch(_Read())

    # Assert
    assert error.value.errors()[0]['loc'] == ('ids',)
    assert 'While resolving _Pair.a.' in error.value.__notes__


@pytest.mark.parametrize('failure', [LookupError, asyncio.CancelledError])
@pytest.mark.anyio
async def test_combined_failure_releases_reservations_and_reports_all_fields(failure):
    # Arrange
    events = []
    app = FastBFF(on_event=events.append)
    calls = []

    @app.queries
    async def users(q: _Users) -> dict[int, str]:
        calls.append(q.ids)
        if len(calls) == 1:
            raise failure()
        return {i: str(i) for i in q.ids}

    @app.queries(_Cards)
    async def cards() -> list[dict]:
        return [{'owner_id': 1, 'reviewer': 2}]

    executor = app.executor_for(_Cards)()

    # Act
    with pytest.raises(failure) as exc:
        await executor.fetch(_Cards())
    retry = await executor.fetch(_Cards())

    # Assert
    if failure is LookupError:
        assert 'While resolving _Card.owner.' in exc.value.__notes__
        assert 'While resolving _Card.reviewer.' in exc.value.__notes__
    assert [e.field for e in events if isinstance(e, ResolveEvent) and e.error_type is failure] == ['owner', 'reviewer']
    assert retry[0].reviewer == '2'
    assert calls == [{1, 2}, {1, 2}]


class _Limited(_Users):
    max_batch_size = 2


@pytest.fixture()
def limited_calls(app):
    calls = []

    @app.queries
    async def users(q: _Limited) -> dict[int, str]:
        calls.append(q.ids)
        if len(calls) == 2:
            raise LookupError
        return {k: str(k) if k in q.ids else 'unexpected' for k in range(5)}

    return calls


def test_explain_reports_batch_limit(app, limited_calls):
    # Arrange
    expected_limit = _Limited.max_batch_size

    # Act
    plan = app.explain(_Limited)

    # Assert
    assert plan.queries[0].max_batch_size == expected_limit
    assert limited_calls == []


@pytest.mark.anyio
async def test_batch_limits_apply_to_misses_and_publish_atomically(app, limited_calls):
    # Arrange
    executor = app.executor_for(_Limited)()
    query = _Limited(ids=range(5))

    # Act
    with pytest.raises(LookupError):
        await executor.fetch(query)
    retry = await executor.fetch(query)
    overlap = await executor.fetch(_Limited(ids={4, 5}))
    absent = await executor.fetch(_Limited(ids={5}))

    # Assert
    assert retry == {i: str(i) for i in range(5)}
    assert overlap == {4: '4'}
    assert absent == {}
    assert list(map(len, limited_calls)) == [2, 2, 2, 2, 1, 1]
    assert limited_calls[-1] == {5}


@pytest.mark.parametrize('limit', [0, -1, True, 1.5])
def test_reject_invalid_handler_limits(app, limit):
    # Arrange
    class Bad(_Users):
        max_batch_size = limit

    def users(q: Bad) -> dict[int, str]:
        return {}

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.queries(users)

    # Assert
    exc_info.match('max_batch_size')
