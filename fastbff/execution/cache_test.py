"""Tests for ``QueryCache`` — the async-native dual-level result cache.

Both cache methods are coroutines, so each scenario is driven with
``asyncio.run(...)`` (no pytest-asyncio plugin required). Cache-key
construction (``build_key`` / ``_to_hashable``) stays synchronous and is
tested directly.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import pytest
from pydantic import BaseModel
from pydantic import Field
from pydantic import field_serializer

from fastbff import Query
from fastbff.exceptions import CacheKeyError
from fastbff.execution.cache import QueryCache
from fastbff.execution.cache import _to_hashable


def _handler() -> None: ...


# ---------------------------------------------------------------------------
# _to_hashable — normalisation of common Pydantic / dataclass / container shapes
# ---------------------------------------------------------------------------


def test_to_hashable_normalises_nested_containers() -> None:
    value = {'a': [1, 2], 'b': {3, 4}, 'c': {'nested': (5, 6)}}
    result = _to_hashable(value)
    assert _to_hashable(value) == result  # deterministic
    assert hash(result) == hash(_to_hashable(value))


def test_to_hashable_handles_pydantic_model() -> None:
    class _Filter(BaseModel):
        name: str
        tags: list[str]

    one = _to_hashable(_Filter(name='x', tags=['a', 'b']))
    two = _to_hashable(_Filter(name='x', tags=['a', 'b']))
    other = _to_hashable(_Filter(name='y', tags=['a', 'b']))

    assert one == two
    assert one != other
    assert hash(one) == hash(two)


def test_to_hashable_handles_nested_model_inside_container() -> None:
    class _Inner(BaseModel):
        n: int

    value = {'items': [_Inner(n=1), _Inner(n=2)]}
    assert _to_hashable(value) == _to_hashable({'items': [_Inner(n=1), _Inner(n=2)]})


def test_to_hashable_handles_dataclass() -> None:
    @dataclass
    class _Coord:
        lat: float
        lon: float

    one = _to_hashable(_Coord(1.0, 2.0))
    two = _to_hashable(_Coord(1.0, 2.0))
    assert one == two
    assert hash(one) == hash(two)


def test_to_hashable_preserves_scalar_type_and_value() -> None:
    stamp = datetime(2026, 5, 30, 12, 0, 0)
    uid = UUID('00000000-0000-0000-0000-000000000001')
    assert _to_hashable(stamp) == (datetime, stamp)
    assert _to_hashable(uid) == (UUID, uid)
    assert _to_hashable('plain') == (str, 'plain')


def test_to_hashable_raises_cache_key_error_for_unhashable() -> None:
    class _Unhashable:
        __hash__ = None  # type: ignore[assignment]

    with pytest.raises(CacheKeyError, match='not hashable'):
        _to_hashable(_Unhashable())


# ---------------------------------------------------------------------------
# build_key
# ---------------------------------------------------------------------------


def test_build_key_uses_model_value_as_part_of_key() -> None:
    class _Filter(BaseModel):
        name: str

    cache = QueryCache()
    key_a = cache.build_key(_handler, {'flt': _Filter(name='a')})
    key_b = cache.build_key(_handler, {'flt': _Filter(name='b')})
    key_a_again = cache.build_key(_handler, {'flt': _Filter(name='a')})

    assert key_a == key_a_again
    assert key_a != key_b


def test_build_key_with_model_does_not_raise() -> None:
    class _Filter(BaseModel):
        when: datetime

    cache = QueryCache()
    key = cache.build_key(_handler, {'flt': _Filter(when=datetime(2026, 1, 1))})
    assert hash(key)  # key is hashable end-to-end


def test_build_key_extra_parts_discriminate() -> None:
    cache = QueryCache()
    key_one = cache.build_key(_handler, {'x': 1}, 'tenant-a')
    key_two = cache.build_key(_handler, {'x': 1}, 'tenant-b')
    assert key_one != key_two


# ---------------------------------------------------------------------------
# get_or_call — call-level memoisation + in-flight dedup
# ---------------------------------------------------------------------------


def test_get_or_call_memoises_on_key() -> None:
    cache = QueryCache()
    calls = 0

    async def fetcher() -> str:
        nonlocal calls
        calls += 1
        return 'result'

    async def scenario() -> tuple[str, str]:
        first = await cache.get_or_call(('k',), fetcher)
        second = await cache.get_or_call(('k',), fetcher)
        return first, second

    first, second = asyncio.run(scenario())

    assert first == second == 'result'
    assert calls == 1  # fetcher ran once, second call served from cache


def test_get_or_call_distinct_keys_each_fetched() -> None:
    cache = QueryCache()
    calls = 0

    async def scenario() -> tuple[str, str]:
        async def make(value: str) -> str:
            nonlocal calls
            calls += 1
            return value

        result_a = await cache.get_or_call(('a',), lambda: make('a'))
        result_b = await cache.get_or_call(('b',), lambda: make('b'))
        return result_a, result_b

    result_a, result_b = asyncio.run(scenario())

    assert result_a == 'a'
    assert result_b == 'b'
    assert calls == 2


def test_get_or_call_concurrent_identical_keys_run_fetcher_once() -> None:
    """Two concurrent ``get_or_call`` for the same key share one in-flight
    future — the fetcher runs at most once."""
    cache = QueryCache()
    calls = 0

    async def fetcher() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)  # keep the fetch in flight while the twin arrives
        return 'once'

    async def scenario() -> list[str]:
        return await asyncio.gather(
            cache.get_or_call(('k',), fetcher),
            cache.get_or_call(('k',), fetcher),
        )

    results = asyncio.run(scenario())

    assert results == ['once', 'once']
    assert calls == 1


def test_get_or_call_failure_is_not_cached() -> None:
    """A raising fetcher propagates and leaves no cached entry, so a retry
    re-runs the fetcher."""
    cache = QueryCache()
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError('boom')
        return 'recovered'

    async def scenario() -> str:
        with pytest.raises(RuntimeError, match='boom'):
            await cache.get_or_call(('k',), flaky)
        return await cache.get_or_call(('k',), flaky)

    assert asyncio.run(scenario()) == 'recovered'
    assert calls == 2


# ---------------------------------------------------------------------------
# get_or_fetch_entities — partial fetch, absence remembered, per-bucket
# ---------------------------------------------------------------------------


def _entity_fetcher(seen: list[frozenset[int]]) -> object:
    """Return one entity value per requested id, recording each fetched id set."""

    async def fetcher(missing: frozenset[int]) -> dict[int, str]:
        seen.append(missing)
        return {i: f'e:{i}' for i in missing}

    return fetcher


def test_get_or_fetch_entities_first_call_fetches_all() -> None:
    cache = QueryCache()
    seen: list[frozenset[int]] = []

    async def scenario() -> dict[int, str]:
        return await cache.get_or_fetch_entities(('users',), frozenset({1, 2, 3}), _entity_fetcher(seen))

    result = asyncio.run(scenario())

    assert result == {1: 'e:1', 2: 'e:2', 3: 'e:3'}
    assert seen == [frozenset({1, 2, 3})]


def test_get_or_fetch_entities_same_ids_not_refetched() -> None:
    cache = QueryCache()
    seen: list[frozenset[int]] = []
    fetcher = _entity_fetcher(seen)

    async def scenario() -> None:
        await cache.get_or_fetch_entities(('users',), frozenset({1, 2, 3}), fetcher)
        await cache.get_or_fetch_entities(('users',), frozenset({1, 2, 3}), fetcher)

    asyncio.run(scenario())

    assert seen == [frozenset({1, 2, 3})]  # second call hit the cache entirely


def test_get_or_fetch_entities_overlapping_fetches_only_missing() -> None:
    cache = QueryCache()
    seen: list[frozenset[int]] = []
    fetcher = _entity_fetcher(seen)

    async def scenario() -> dict[int, str]:
        await cache.get_or_fetch_entities(('users',), frozenset({1, 2, 3}), fetcher)
        return await cache.get_or_fetch_entities(('users',), frozenset({2, 3, 4}), fetcher)

    result = asyncio.run(scenario())

    assert result == {2: 'e:2', 3: 'e:3', 4: 'e:4'}
    assert seen == [frozenset({1, 2, 3}), frozenset({4})]  # only the missing id 4 refetched


def test_get_or_fetch_entities_absence_is_remembered() -> None:
    """Ids 2/3 have no backing entity; their absence is remembered via MISSING,
    so an overlapping request fetches only the genuinely-new id."""
    cache = QueryCache()
    seen: list[frozenset[int]] = []

    async def fetcher(missing: frozenset[int]) -> dict[int, str]:
        seen.append(missing)
        return {i: f'e:{i}' for i in missing if i not in {2, 3}}

    async def scenario() -> tuple[dict[int, str], dict[int, str]]:
        first = await cache.get_or_fetch_entities(('users',), frozenset({1, 2, 3}), fetcher)
        second = await cache.get_or_fetch_entities(('users',), frozenset({2, 3, 4}), fetcher)
        return first, second

    first, second = asyncio.run(scenario())

    assert first == {1: 'e:1'}  # absent ids excluded from the returned mapping
    assert second == {4: 'e:4'}  # ids 2/3 known-absent, not refetched
    assert seen == [frozenset({1, 2, 3}), frozenset({4})]


def test_get_or_fetch_entities_distinct_buckets_do_not_share() -> None:
    """Different bucket keys keep independent entity maps — no cross-serving."""
    cache = QueryCache()
    seen_a: list[frozenset[int]] = []
    seen_b: list[frozenset[int]] = []

    async def scenario() -> tuple[dict[int, str], dict[int, str]]:
        bucket_a = await cache.get_or_fetch_entities(('a',), frozenset({1, 2}), _entity_fetcher(seen_a))
        bucket_b = await cache.get_or_fetch_entities(('b',), frozenset({1, 2}), _entity_fetcher(seen_b))
        return bucket_a, bucket_b

    bucket_a, bucket_b = asyncio.run(scenario())

    assert bucket_a == {1: 'e:1', 2: 'e:2'}
    assert bucket_b == {1: 'e:1', 2: 'e:2'}
    assert seen_a == [frozenset({1, 2})]  # bucket b's fetch did not satisfy bucket a
    assert seen_b == [frozenset({1, 2})]


def test_cache_key_includes_excluded_fields_and_ignores_serializers(app):
    class Scope(BaseModel, extra='allow'):
        tenant: int = Field(exclude=True)
        region: str

        @field_serializer('region')
        def redact(self, value):
            return 'hidden'

    class Get(Query[str]):
        scope: Scope

    @app.queries
    async def fetch(query: Get) -> str:
        scope = query.scope
        return f'{scope.tenant}-{scope.region}-{scope.extra}'

    async def scenario():
        ex = app.finalize()()
        return [
            await ex.fetch(Get(scope=Scope(tenant=t, region=r, extra=e)))
            for t, r, e in [(1, 'a', 1), (2, 'a', 1), (2, 'b', 1), (2, 'b', 2)]
        ]

    assert asyncio.run(scenario()) == ['1-a-1', '2-a-1', '2-b-1', '2-b-2']


def test_type_identity_is_preserved_at_every_depth():
    class Left(BaseModel):
        n: int

    class Right(BaseModel):
        n: int

    @dataclass
    class Pair:
        item: object

    @dataclass
    class OtherPair:
        item: object

    values = [
        1,
        True,
        1.0,
        [1],
        (1,),
        {1},
        frozenset({1}),
        {1: 'v'},
        {True: 'v'},
        Left(n=1),
        Right(n=1),
        {'n': 1},
        Pair(Left(n=1)),
        Pair(Right(n=1)),
        OtherPair(Left(n=1)),
    ]
    assert len({_to_hashable({'item': v}) for v in values}) == len(values)


def test_custom_key_is_normalized_and_namespaced(app):
    calls = []

    class Get(Query[str]):
        name: str

        def cache_key(self):
            return [self.name.casefold()]

    class Other(Get):
        pass

    @app.queries
    async def fetch(q: Get) -> str:
        calls.append(q.name)
        return q.name.lower()

    @app.queries
    async def other(q: Other) -> str:
        return 'other'

    async def scenario():
        ex = app.finalize()()
        assert await ex.fetch(Get(name='A')) == await ex.fetch(Get(name='a')) == 'a'
        assert await ex.fetch(Other(name='a')) == 'other'

    asyncio.run(scenario())
    assert calls == ['A']


def test_cyclic_key_has_actionable_error():
    value = []
    value.append(value)
    with pytest.raises(CacheKeyError, match='cache_key'):
        QueryCache().build_key(_handler, value)


def test_cancelled_waiter_cannot_cancel_other_subscribers():
    cache = QueryCache()

    async def scenario():
        start = asyncio.Event()
        release = asyncio.Event()

        async def handler():
            start.set()
            await release.wait()
            return 7

        def request():
            return asyncio.create_task(cache.get_or_call(('shared',), handler))

        producer = request()
        await start.wait()
        cancelled, other = request(), request()
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        release.set()
        assert await producer == await other == 7

    asyncio.run(scenario())


@pytest.mark.parametrize('cancel', [True, False])
def test_producer_failure_releases_subscribers_and_permits_retry(cancel):
    cache = QueryCache()

    async def scenario():
        start = asyncio.Event()
        release = asyncio.Event()

        async def handler():
            start.set()
            await release.wait()
            raise ValueError('failed')

        producer = asyncio.create_task(cache.get_or_call(('key',), handler))
        await start.wait()
        other = asyncio.create_task(cache.get_or_call(('key',), handler))
        await asyncio.sleep(0)
        if cancel:
            producer.cancel()
        release.set()
        outcomes = await asyncio.gather(producer, other, return_exceptions=True)
        error = asyncio.CancelledError if cancel else ValueError
        assert all(isinstance(outcome, error) for outcome in outcomes)
        assert await cache.get_or_call(('key',), lambda: asyncio.sleep(0, result=3)) == 3

    asyncio.run(scenario())


@pytest.mark.parametrize('parallel', [True, False])
def test_cycle_across_queries_raises_instead_of_waiting_forever(app, parallel):
    from fastbff import QueryCycleError
    from fastbff import QueryExecutor

    class Q(Query[int]):
        k: int

    rendezvous = asyncio.Barrier(2)

    @app.queries
    async def handler(q: Q, executor: QueryExecutor) -> int:
        if parallel:
            await rendezvous.wait()
        return await executor.fetch(Q(k=1 - q.k))

    async def scenario():
        executor = app.finalize()()
        async with asyncio.timeout(3):
            outcomes = await asyncio.gather(
                *(executor.fetch(Q(k=i)) for i in range(2 if parallel else 1)),
                return_exceptions=True,
            )
        assert all(isinstance(outcome, QueryCycleError) for outcome in outcomes)

    asyncio.run(scenario())


def test_overlapping_entity_calls_reserve_new_ids_before_joining():
    cache = QueryCache()
    claimed = []
    barrier = asyncio.Barrier(2)

    async def fetch(ids):
        claimed.append(ids)
        await barrier.wait()
        return {n: str(n) for n in ids if n != 2}

    async def scenario():
        async with asyncio.timeout(3):
            a, b = await asyncio.gather(
                cache.get_or_fetch_entities(('bucket',), frozenset({1, 2}), fetch),
                cache.get_or_fetch_entities(('bucket',), frozenset({2, 3}), fetch),
            )
            assert a == {1: '1'} and b == {3: '3'}
            assert await cache.get_or_fetch_entities(('bucket',), frozenset({2}), fetch) == {}

    asyncio.run(scenario())
    assert claimed == [{1, 2}, {3}]


def test_entity_batch_only_publishes_requested_ids_and_preserves_key_types():
    cache = QueryCache()
    calls = []

    async def fetch(ids):
        key = next(iter(ids))
        calls.append(type(key))
        return {0: 'unrequested', key: type(key).__name__}

    async def scenario():
        for key in (1, True, 0):
            assert await cache.get_or_fetch_entities(('bucket',), frozenset({key}), fetch) == {key: type(key).__name__}

    asyncio.run(scenario())
    assert calls == [int, bool, int]


@pytest.mark.parametrize('cancel_owner', [True, False])
def test_entity_cancellation_and_retry(cancel_owner):
    cache = QueryCache()

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def fetch(ids):
            calls.append(ids)
            started.set()
            await release.wait()
            return {1: 'one'}

        def request():
            return asyncio.create_task(cache.get_or_fetch_entities(('bucket',), frozenset({1}), fetch))

        owner = request()
        await started.wait()
        subscriber = request()
        other = request()
        await asyncio.sleep(0)
        (owner if cancel_owner else subscriber).cancel()
        release.set()
        outcomes = await asyncio.gather(owner, subscriber, other, return_exceptions=True)
        if cancel_owner:
            assert all(isinstance(outcome, asyncio.CancelledError) for outcome in outcomes)
        else:
            assert outcomes[0] == outcomes[2] == {1: 'one'}
            assert isinstance(outcomes[1], asyncio.CancelledError)
        assert await request() == {1: 'one'}
        assert len(calls) == (2 if cancel_owner else 1)

    asyncio.run(scenario())


def test_extras_cannot_mask_a_declared_discriminator_at_any_depth(app):
    class Filters(BaseModel, extra='allow'):
        tenant: str = Field(alias='tenantId')

    class Get(Query[str], extra='allow'):
        region: str = Field(alias='regionId')
        filters: Filters

    @app.queries
    async def get(q: Get) -> str:
        return f'{q.region}/{q.filters.tenant}/{q.model_extra["region"]}'

    async def run():
        ex = app.finalize()()
        results = []
        for region, tenant, extra in [('us', '1', 'x'), ('eu', '1', 'x'), ('eu', '2', 'x'), ('eu', '2', 'y')]:
            scope = Filters(tenantId=tenant, tenant='ignored')
            results.append(await ex.fetch(Get(regionId=region, region=extra, filters=scope)))
        return results

    assert asyncio.run(run()) == ['us/1/x', 'eu/1/x', 'eu/2/x', 'eu/2/y']


def test_read_only_mappings_preserve_runtime_type_and_contents():
    from types import MappingProxyType

    raw = {'a': [1, 2]}
    view = MappingProxyType(raw)
    key = _to_hashable(view)
    assert key != _to_hashable(raw)
    assert key == _to_hashable(MappingProxyType({'a': [1, 2]}))
    raw['a'].append(3)
    assert _to_hashable(view) != key
