"""Cache keys, call-level memoisation and per-entity reservations."""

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
    # Arrange
    value = {'a': [1, 2], 'b': {3, 4}, 'c': {'nested': (5, 6)}}

    # Act
    result = _to_hashable(value)
    repeated = _to_hashable(value)

    # Assert
    assert repeated == result
    assert hash(result) == hash(repeated)


def test_to_hashable_handles_pydantic_model() -> None:
    # Arrange
    class _Filter(BaseModel):
        name: str
        tags: list[str]

    # Act
    one = _to_hashable(_Filter(name='x', tags=['a', 'b']))
    two = _to_hashable(_Filter(name='x', tags=['a', 'b']))
    other = _to_hashable(_Filter(name='y', tags=['a', 'b']))

    # Assert
    assert one == two
    assert one != other
    assert hash(one) == hash(two)


def test_to_hashable_handles_nested_model_inside_container() -> None:
    # Arrange
    class _Inner(BaseModel):
        n: int

    value = {'items': [_Inner(n=1), _Inner(n=2)]}
    equivalent = {'items': [_Inner(n=1), _Inner(n=2)]}

    # Act
    key = _to_hashable(value)
    other_key = _to_hashable(equivalent)

    # Assert
    assert key == other_key


def test_to_hashable_handles_dataclass() -> None:
    # Arrange
    @dataclass
    class _Coord:
        lat: float
        lon: float

    # Act
    one = _to_hashable(_Coord(1.0, 2.0))
    two = _to_hashable(_Coord(1.0, 2.0))

    # Assert
    assert one == two
    assert hash(one) == hash(two)


@pytest.mark.parametrize('value', [datetime(2026, 5, 30, 12), UUID(int=1), 'plain'], ids=['datetime', 'uuid', 'string'])
def test_to_hashable_preserves_scalar_type_and_value(value) -> None:
    # Arrange
    expected = (type(value), value)

    # Act
    key = _to_hashable(value)

    # Assert
    assert key == expected


def test_to_hashable_raises_cache_key_error_for_unhashable() -> None:
    # Arrange
    class _Unhashable:
        __hash__ = None  # type: ignore[assignment]

    # Act
    with pytest.raises(CacheKeyError) as exc_info:
        _to_hashable(_Unhashable())

    # Assert
    exc_info.match('not hashable')


# ---------------------------------------------------------------------------
# build_key
# ---------------------------------------------------------------------------


def test_build_key_uses_model_value_as_part_of_key() -> None:
    # Arrange
    class _Filter(BaseModel):
        name: str

    cache = QueryCache()

    # Act
    key_a = cache.build_key(_handler, {'flt': _Filter(name='a')})
    key_b = cache.build_key(_handler, {'flt': _Filter(name='b')})
    key_a_again = cache.build_key(_handler, {'flt': _Filter(name='a')})

    # Assert
    assert key_a == key_a_again
    assert key_a != key_b


def test_build_key_with_model_does_not_raise() -> None:
    # Arrange
    class _Filter(BaseModel):
        when: datetime

    cache = QueryCache()
    filters = {'flt': _Filter(when=datetime(2026, 1, 1))}

    # Act
    key = cache.build_key(_handler, filters)

    # Assert
    assert isinstance(hash(key), int)


def test_build_key_extra_parts_discriminate() -> None:
    # Arrange
    cache = QueryCache()

    # Act
    key_one = cache.build_key(_handler, {'x': 1}, 'tenant-a')
    key_two = cache.build_key(_handler, {'x': 1}, 'tenant-b')

    # Assert
    assert key_one != key_two


# ---------------------------------------------------------------------------
# get_or_call — call-level memoisation + in-flight dedup
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_get_or_call_memoises_on_key() -> None:
    # Arrange
    cache = QueryCache()
    calls = 0

    async def fetcher() -> str:
        nonlocal calls
        calls += 1
        return 'result'

    # Act
    first = await cache.get_or_call(('k',), fetcher)
    second = await cache.get_or_call(('k',), fetcher)

    # Assert
    assert first == second == 'result'
    assert calls == 1  # fetcher ran once, second call served from cache


@pytest.mark.anyio
async def test_get_or_call_distinct_keys_each_fetched() -> None:
    # Arrange
    cache = QueryCache()
    calls = 0

    async def make(value: str) -> str:
        nonlocal calls
        calls += 1
        return value

    # Act
    result_a = await cache.get_or_call(('a',), lambda: make('a'))
    result_b = await cache.get_or_call(('b',), lambda: make('b'))

    # Assert
    assert result_a == 'a'
    assert result_b == 'b'
    assert calls == 2


@pytest.mark.anyio
async def test_get_or_call_concurrent_identical_keys_run_fetcher_once() -> None:
    """Two concurrent ``get_or_call`` for the same key share one in-flight
    future — the fetcher runs at most once."""

    # Arrange
    cache = QueryCache()
    calls = 0

    async def fetcher() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)  # keep the fetch in flight while the twin arrives
        return 'once'

    # Act
    results = await asyncio.gather(
        cache.get_or_call(('k',), fetcher),
        cache.get_or_call(('k',), fetcher),
    )

    # Assert
    assert results == ['once', 'once']
    assert calls == 1


@pytest.mark.anyio
async def test_get_or_call_failure_is_not_cached() -> None:
    """A raising fetcher propagates and leaves no cached entry, so a retry
    re-runs the fetcher."""

    # Arrange
    cache = QueryCache()
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError('boom')
        return 'recovered'

    # Act
    with pytest.raises(RuntimeError) as exc_info:
        await cache.get_or_call(('k',), flaky)
    retry = await cache.get_or_call(('k',), flaky)

    # Assert
    exc_info.match('boom')
    assert retry == 'recovered'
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


@pytest.mark.anyio
async def test_get_or_fetch_entities_first_call_fetches_all() -> None:
    # Arrange
    cache = QueryCache()
    seen: list[frozenset[int]] = []
    fetcher = _entity_fetcher(seen)

    # Act
    result = await cache.get_or_fetch_entities(('users',), frozenset({1, 2, 3}), fetcher)

    # Assert
    assert result == {1: 'e:1', 2: 'e:2', 3: 'e:3'}
    assert seen == [frozenset({1, 2, 3})]


@pytest.mark.anyio
async def test_get_or_fetch_entities_same_ids_not_refetched() -> None:
    # Arrange
    cache = QueryCache()
    seen: list[frozenset[int]] = []
    fetcher = _entity_fetcher(seen)

    # Act
    await cache.get_or_fetch_entities(('users',), frozenset({1, 2, 3}), fetcher)
    await cache.get_or_fetch_entities(('users',), frozenset({1, 2, 3}), fetcher)

    # Assert
    assert seen == [frozenset({1, 2, 3})]  # second call hit the cache entirely


@pytest.mark.anyio
async def test_get_or_fetch_entities_overlapping_fetches_only_missing() -> None:
    # Arrange
    cache = QueryCache()
    seen: list[frozenset[int]] = []
    fetcher = _entity_fetcher(seen)

    # Act
    await cache.get_or_fetch_entities(('users',), frozenset({1, 2, 3}), fetcher)
    result = await cache.get_or_fetch_entities(('users',), frozenset({2, 3, 4}), fetcher)

    # Assert
    assert result == {2: 'e:2', 3: 'e:3', 4: 'e:4'}
    assert seen == [frozenset({1, 2, 3}), frozenset({4})]  # only the missing id 4 refetched


@pytest.mark.anyio
async def test_get_or_fetch_entities_absence_is_remembered() -> None:
    """Ids 2/3 have no backing entity; their absence is remembered via MISSING,
    so an overlapping request fetches only the genuinely-new id."""

    # Arrange
    cache = QueryCache()
    seen: list[frozenset[int]] = []

    async def fetcher(missing: frozenset[int]) -> dict[int, str]:
        seen.append(missing)
        return {i: f'e:{i}' for i in missing if i not in {2, 3}}

    # Act
    first = await cache.get_or_fetch_entities(('users',), frozenset({1, 2, 3}), fetcher)
    second = await cache.get_or_fetch_entities(('users',), frozenset({2, 3, 4}), fetcher)

    # Assert
    assert first == {1: 'e:1'}  # absent ids excluded from the returned mapping
    assert second == {4: 'e:4'}  # ids 2/3 known-absent, not refetched
    assert seen == [frozenset({1, 2, 3}), frozenset({4})]


@pytest.mark.anyio
async def test_get_or_fetch_entities_distinct_buckets_do_not_share() -> None:
    """Different bucket keys keep independent entity maps — no cross-serving."""

    # Arrange
    cache = QueryCache()
    seen_a: list[frozenset[int]] = []
    seen_b: list[frozenset[int]] = []

    # Act
    bucket_a = await cache.get_or_fetch_entities(('a',), frozenset({1, 2}), _entity_fetcher(seen_a))
    bucket_b = await cache.get_or_fetch_entities(('b',), frozenset({1, 2}), _entity_fetcher(seen_b))

    # Assert
    assert bucket_a == {1: 'e:1', 2: 'e:2'}
    assert bucket_b == {1: 'e:1', 2: 'e:2'}
    assert seen_a == [frozenset({1, 2})]  # bucket b's fetch did not satisfy bucket a
    assert seen_b == [frozenset({1, 2})]


@pytest.mark.anyio
async def test_cache_key_includes_excluded_fields_and_ignores_serializers(app):
    # Arrange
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

    executor = app.finalize()()
    inputs = [(1, 'a', 1), (2, 'a', 1), (2, 'b', 1), (2, 'b', 2)]
    queries = [Get(scope=Scope(tenant=t, region=r, extra=e)) for t, r, e in inputs]

    # Act
    results = [await executor.fetch(query) for query in queries]

    # Assert
    assert results == ['1-a-1', '2-a-1', '2-b-1', '2-b-2']


def test_type_identity_is_preserved_at_every_depth():
    # Arrange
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

    # Act
    keys = {_to_hashable({'item': v}) for v in values}

    # Assert
    assert len(keys) == len(values)


@pytest.mark.anyio
async def test_custom_key_is_normalized_and_namespaced(app):
    # Arrange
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

    ex = app.finalize()()

    # Act
    first = await ex.fetch(Get(name='A'))
    normalized = await ex.fetch(Get(name='a'))
    separate = await ex.fetch(Other(name='a'))

    # Assert
    assert first == normalized == 'a'
    assert separate == 'other'
    assert calls == ['A']


def test_cyclic_key_has_actionable_error():
    # Arrange
    cache = QueryCache()
    value = []
    value.append(value)

    # Act
    with pytest.raises(CacheKeyError) as exc_info:
        cache.build_key(_handler, value)

    # Assert
    exc_info.match('cache_key')


@pytest.mark.anyio
async def test_cancelled_waiter_cannot_cancel_other_subscribers():
    # Arrange
    cache = QueryCache()
    start = asyncio.Event()
    release = asyncio.Event()

    async def handler():
        start.set()
        await release.wait()
        return 7

    def request():
        return asyncio.create_task(cache.get_or_call(('shared',), handler))

    # Both waiters must have joined the producer before one cancels.
    producer = request()
    await start.wait()
    cancelled, other = request(), request()
    await asyncio.sleep(0)

    # Act
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    release.set()
    results = await asyncio.gather(producer, other)

    # Assert
    assert results == [7, 7]


@pytest.mark.parametrize('cancel', [True, False])
@pytest.mark.anyio
async def test_producer_failure_releases_subscribers_and_permits_retry(cancel):
    # Arrange
    cache = QueryCache()
    error = asyncio.CancelledError if cancel else ValueError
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

    # Act
    if cancel:
        producer.cancel()
    release.set()
    outcomes = await asyncio.gather(producer, other, return_exceptions=True)
    retry = await cache.get_or_call(('key',), lambda: asyncio.sleep(0, result=3))

    # Assert
    assert all(isinstance(outcome, error) for outcome in outcomes)
    assert retry == 3


@pytest.mark.parametrize('parallel', [True, False])
@pytest.mark.anyio
async def test_cycle_across_queries_raises_instead_of_waiting_forever(app, parallel):
    # Arrange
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

    executor = app.finalize()()

    # Act
    async with asyncio.timeout(3):
        outcomes = await asyncio.gather(
            *(executor.fetch(Q(k=i)) for i in range(2 if parallel else 1)),
            return_exceptions=True,
        )

    # Assert
    assert all(isinstance(outcome, QueryCycleError) for outcome in outcomes)


@pytest.mark.anyio
async def test_overlapping_entity_calls_reserve_new_ids_before_joining():
    # Arrange
    cache = QueryCache()
    claimed = []
    barrier = asyncio.Barrier(2)

    async def fetch(ids):
        claimed.append(ids)
        await barrier.wait()
        return {n: str(n) for n in ids if n != 2}

    # Act
    async with asyncio.timeout(3):
        a, b = await asyncio.gather(
            cache.get_or_fetch_entities(('bucket',), frozenset({1, 2}), fetch),
            cache.get_or_fetch_entities(('bucket',), frozenset({2, 3}), fetch),
        )
        missing = await cache.get_or_fetch_entities(('bucket',), frozenset({2}), fetch)

    # Assert
    assert a == {1: '1'}
    assert b == {3: '3'}
    assert missing == {}
    assert claimed == [{1, 2}, {3}]


@pytest.mark.anyio
async def test_entity_batch_only_publishes_requested_ids_and_preserves_key_types():
    # Arrange
    cache = QueryCache()
    calls = []

    async def fetch(ids):
        key = next(iter(ids))
        calls.append(type(key))
        return {0: 'unrequested', key: type(key).__name__}

    # Act
    results = [await cache.get_or_fetch_entities(('bucket',), frozenset({key}), fetch) for key in (1, True, 0)]

    # Assert
    assert results == [{1: 'int'}, {True: 'bool'}, {0: 'int'}]
    assert calls == [int, bool, int]


@pytest.mark.parametrize('cancel_owner', [True, False])
@pytest.mark.anyio
async def test_entity_cancellation_and_retry(cancel_owner):
    # Arrange
    cache = QueryCache()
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

    # Act
    (owner if cancel_owner else subscriber).cancel()
    release.set()
    outcomes = await asyncio.gather(owner, subscriber, other, return_exceptions=True)
    retry = await request()

    # Assert
    if cancel_owner:
        assert all(isinstance(outcome, asyncio.CancelledError) for outcome in outcomes)
    else:
        assert outcomes[0] == outcomes[2] == {1: 'one'}
        assert isinstance(outcomes[1], asyncio.CancelledError)
    assert retry == {1: 'one'}
    assert len(calls) == (2 if cancel_owner else 1)


@pytest.mark.anyio
async def test_extras_cannot_mask_a_declared_discriminator_at_any_depth(app):
    # Arrange
    class Filters(BaseModel, extra='allow'):
        tenant: str = Field(alias='tenantId')

    class Get(Query[str], extra='allow'):
        region: str = Field(alias='regionId')
        filters: Filters

    @app.queries
    async def get(q: Get) -> str:
        return f'{q.region}/{q.filters.tenant}/{q.model_extra["region"]}'

    executor = app.finalize()()
    queries = []
    for region, tenant, extra in [('us', '1', 'x'), ('eu', '1', 'x'), ('eu', '2', 'x'), ('eu', '2', 'y')]:
        scope = Filters(tenantId=tenant, tenant='ignored')
        queries.append(Get(regionId=region, region=extra, filters=scope))

    # Act
    results = [await executor.fetch(query) for query in queries]

    # Assert
    assert results == ['us/1/x', 'eu/1/x', 'eu/2/x', 'eu/2/y']


def test_read_only_mappings_preserve_runtime_type_and_contents():
    # Arrange
    from types import MappingProxyType

    raw = {'a': [1, 2]}
    view = MappingProxyType(raw)
    equivalent = MappingProxyType({'a': [1, 2]})

    # Act
    key = _to_hashable(view)
    raw_key = _to_hashable(raw)
    equivalent_key = _to_hashable(equivalent)
    raw['a'].append(3)
    updated_key = _to_hashable(view)

    # Assert
    assert key != raw_key
    assert key == equivalent_key
    assert updated_key != key
