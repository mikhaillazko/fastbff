"""Property checks over freshly generated cache inputs and concurrent batches."""

import asyncio
from collections import Counter
from copy import deepcopy
from typing import Any

from hypothesis import given
from hypothesis import settings
from hypothesis import strategies as st
from pydantic import Field

from fastbff import EntityQuery
from fastbff import FastBFF
from fastbff import Query
from fastbff.execution.cache import QueryCache


class _Request(Query[int], extra='allow'):
    region: str = Field(exclude=True)
    filters: dict[str, Any]


values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=10) | st.binary(max_size=10),
    lambda s: st.lists(s, max_size=4) | st.tuples(s, s) | st.dictionaries(st.text(max_size=4), s, max_size=3),
    max_leaves=12,
)


@given(st.dictionaries(st.text(max_size=5), values, max_size=5), st.text(max_size=10))
def test_cache_key_is_independent_of_mapping_order_and_retains_all_fields(filters, region):
    cache = QueryCache()
    original = _Request(filters=filters, region=region, extra_key=[True])
    equivalent = _Request(filters=dict(reversed(deepcopy(filters).items())), region=region, extra_key=[True])
    key = cache.query_key(original)
    assert key == cache.query_key(equivalent)
    assert hash(key) == hash(cache.query_key(equivalent))
    assert key != cache.query_key(original.model_copy(update={'region': region + '!'}))
    assert key != cache.query_key(original.model_copy(update={'extra_key': [1]}))


class _Entities(EntityQuery[int, str]):
    tenant: int
    ids: frozenset[int]


batches = st.lists(
    st.tuples(st.integers(0, 3), st.frozensets(st.integers(0, 15), max_size=7)),
    min_size=1,
    max_size=15,
)


@settings(max_examples=75, deadline=None)
@given(batches)
def test_overlapping_entity_batches_claim_each_tenant_key_once(requests):
    app = FastBFF()
    calls = Counter()

    def backend(tenant, ids):
        return {key: f'{tenant}/{key}' for key in ids if (key + tenant) % 3}

    @app.queries
    async def entities(query: _Entities) -> dict[int, str]:
        assert query.ids
        calls.update((query.tenant, key) for key in query.ids)
        await asyncio.sleep(0)
        return backend(query.tenant, query.ids)

    async def run():
        executor = app.finalize()()
        queries = [_Entities(tenant=tenant, ids=ids) for tenant, ids in requests]
        parallel = await asyncio.gather(*(executor.fetch(q) for q in queries))
        expected = [backend(tenant, ids) for tenant, ids in requests]
        assert parallel == expected
        # A second pass also exercises cached absences.
        assert [await executor.fetch(q) for q in queries] == expected

    asyncio.run(run())
    assert calls == Counter({(tenant, key): 1 for tenant, ids in requests for key in ids})
