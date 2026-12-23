"""Property checks over freshly generated cache inputs and concurrent batches."""

import asyncio
from collections import Counter
from copy import deepcopy
from typing import Any

import pytest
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


filters = st.dictionaries(st.text(max_size=5), values, max_size=5)


@given(filters, st.text(max_size=10))
def test_cache_key_is_independent_of_mapping_order(entries, region):
    # Arrange
    cache = QueryCache()
    original = _Request(filters=entries, region=region, extra_key=[True])
    equivalent = _Request(filters=dict(reversed(deepcopy(entries).items())), region=region, extra_key=[True])

    # Act
    key = cache.query_key(original)
    equivalent_key = cache.query_key(equivalent)

    # Assert
    assert key == equivalent_key
    assert hash(key) == hash(equivalent_key)


@given(filters, st.text(max_size=10))
def test_cache_key_retains_excluded_and_extra_fields(entries, region):
    # Arrange
    cache = QueryCache()
    original = _Request(filters=entries, region=region, extra_key=[True])
    different_region = original.model_copy(update={'region': region + '!'})
    different_extra = original.model_copy(update={'extra_key': [1]})

    # Act
    key = cache.query_key(original)
    region_key = cache.query_key(different_region)
    extra_key = cache.query_key(different_extra)

    # Assert
    assert key != region_key
    assert key != extra_key


class _Entities(EntityQuery[int, str]):
    tenant: int
    ids: frozenset[int]


batches = st.lists(
    st.tuples(st.integers(0, 3), st.frozensets(st.integers(0, 15), max_size=7)),
    min_size=1,
    max_size=15,
)


@pytest.mark.anyio
@settings(max_examples=75, deadline=None)
@given(batches)
async def test_overlapping_entity_batches_claim_each_tenant_key_once(requests):
    # Arrange
    app = FastBFF()
    calls = []

    def backend(tenant, ids):
        return {key: f'{tenant}/{key}' for key in ids if (key + tenant) % 3}

    @app.queries
    async def entities(query: _Entities) -> dict[int, str]:
        calls.append(query)
        await asyncio.sleep(0)
        return backend(query.tenant, query.ids)

    executor = app.finalize()()
    queries = [_Entities(tenant=tenant, ids=ids) for tenant, ids in requests]
    expected = [backend(tenant, ids) for tenant, ids in requests]
    expected_calls = Counter({(tenant, key): 1 for tenant, ids in requests for key in ids})

    # Act
    parallel = await asyncio.gather(*(executor.fetch(q) for q in queries))
    # A second pass also exercises cached absences.
    cached = [await executor.fetch(q) for q in queries]

    # Assert
    assert parallel == expected
    assert cached == expected
    assert all(call.ids for call in calls)
    assert Counter((call.tenant, key) for call in calls for key in call.ids) == expected_calls
