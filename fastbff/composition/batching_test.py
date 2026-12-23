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


def test_exhaustive_small_pages_match_per_key_lookups_and_use_one_batch(app):
    rows = []
    calls = []

    @app.queries
    async def users(q: _Users) -> dict[int, str]:
        calls.append(q.ids)
        return {key: str(key) for key in q.ids if key != 30}

    @app.queries(_Cards)
    async def cards() -> list[dict]:
        return rows

    provider = app.executor_for(_Cards)
    assert 'batch owner, reviewer' in str(app.explain(_Cards))

    async def check():
        for size in range(4):
            for keys in product((10, 20, 30), repeat=size * 2):
                rows[:] = [{'owner_id': a, 'reviewer': b} for a, b in zip(keys[::2], keys[1::2], strict=True)]
                calls.clear()
                executor = provider()
                result = await executor.fetch(_Cards())
                names = {10: '10', 20: '20'}
                assert [(r.owner, r.reviewer) for r in result] == [
                    (names.get(r['owner_id']), names.get(r['reviewer'])) for r in rows
                ]
                assert calls == ([frozenset(keys)] if keys else [])
                assert all(isinstance(row['owner_id'], int) for row in rows)

    asyncio.run(check())


@pytest.mark.parametrize('parallel', [False, True])
def test_batches_report_each_field_and_respect_negative_cache_entries(parallel):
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

    async def check():
        ex = app.executor_for(_Cards)()
        await ex.fetch(_Users(ids={30}))
        rows = await ex.fetch(_Cards())
        assert [(r.owner, r.reviewer) for r in rows] == [('10', None), ('20', None), ('20', '20')]
        assert 'reviewer' not in rows[0].model_fields_set
        assert 'reviewer' in rows[1].model_fields_set

    asyncio.run(check())
    assert calls == [{30}, {10, 20}]
    assert [(e.field, e.batch_size) for e in events if isinstance(e, ResolveEvent)] == [('owner', 2), ('reviewer', 2)]
    batch = next(e for e in events if isinstance(e, QueryEvent) and e.cache == 'partial')
    assert (batch.requested, batch.missing) == (3, 2)


@pytest.mark.parametrize('reason', ['extra', 'limit', 'disabled'])
def test_independent_inputs_constrained_collections_and_opt_out_stay_separate(app, reason):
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

    assert asyncio.run(app.executor_for(Read)().fetch(Read())) == Pair(a='1', b='2')
    assert calls == [{1}, {2}]


def test_sibling_keys_cannot_satisfy_another_fields_minimum_length(app):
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

    with pytest.raises(ValidationError) as error:
        asyncio.run(app.executor_for(_Read)().fetch(_Read()))
    assert error.value.errors()[0]['loc'] == ('ids',)
    assert 'While resolving _Pair.a.' in error.value.__notes__


@pytest.mark.parametrize('failure', [LookupError, asyncio.CancelledError])
def test_combined_failure_releases_reservations_and_reports_all_fields(failure):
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

    async def run():
        ex = app.executor_for(_Cards)()
        with pytest.raises(failure) as exc:
            await ex.fetch(_Cards())
        if failure is LookupError:
            assert 'While resolving _Card.owner.' in exc.value.__notes__
            assert 'While resolving _Card.reviewer.' in exc.value.__notes__
        assert [e.field for e in events if isinstance(e, ResolveEvent) and e.error_type is failure] == [
            'owner',
            'reviewer',
        ]
        assert (await ex.fetch(_Cards()))[0].reviewer == '2'

    asyncio.run(run())
    assert calls == [{1, 2}, {1, 2}]


def test_batch_limits_apply_to_misses_and_publish_atomically(app):
    class Limited(_Users):
        max_batch_size = 2

    calls = []

    @app.queries
    async def users(q: Limited) -> dict[int, str]:
        calls.append(q.ids)
        if len(calls) == 2:
            raise LookupError
        return {k: str(k) if k in q.ids else 'unexpected' for k in range(5)}

    assert app.explain(Limited).queries[0].max_batch_size == 2

    async def check():
        ex = app.executor_for(Limited)()
        query = Limited(ids=range(5))
        with pytest.raises(LookupError):
            await ex.fetch(query)
        assert await ex.fetch(query) == {i: str(i) for i in range(5)}
        assert await ex.fetch(Limited(ids={4, 5})) == {4: '4'}
        assert await ex.fetch(Limited(ids={5})) == {}

    asyncio.run(check())
    assert list(map(len, calls)) == [2, 2, 2, 2, 1, 1]
    assert calls[-1] == {5}


@pytest.mark.parametrize('limit', [0, -1, True, 1.5])
def test_reject_invalid_handler_limits(app, limit):
    class Bad(_Users):
        max_batch_size = limit

    with pytest.raises(QueryRegistrationError, match='max_batch_size'):

        @app.queries
        def users(q: Bad) -> dict[int, str]:
            return {}
