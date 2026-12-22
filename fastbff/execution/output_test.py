"""Output validation is independent of relation planning and happens before caching."""

import asyncio
from collections.abc import Mapping
from typing import Annotated
from typing import TypedDict

import pytest
from pydantic import BaseModel
from pydantic import Field
from pydantic import ValidationError

from fastbff import EntityQuery
from fastbff import Query
from fastbff import QueryRegistrationError
from fastbff import Resolve


class _User(BaseModel):
    id: int


class _Users(EntityQuery[int, _User]):
    ids: frozenset[int]


def test_plain_dto_mapping_and_optional_list(app):
    class Get(Query[_User]):
        pass

    class Raw(TypedDict):
        id: str

    class Page(Query[list[_User] | None]):
        empty: bool

    @app.queries(Get)
    async def get() -> Mapping[str, str]:
        return {'id': '5'}

    @app.queries
    async def page(query: Page) -> list[Raw] | None:
        return None if query.empty else [{'id': '1'}]

    async def scenario():
        ex = app.finalize()()
        assert await ex.fetch(Get()) == _User(id=5)
        assert await ex.fetch(Page(empty=False)) == [_User(id=1)]
        assert await ex.fetch(Page(empty=True)) is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    'target,actual',
    [(int, dict), (_User, list[dict]), (list[_User], dict), (list[int], list[dict]), (_User, dict | None)],
)
def test_bad_row_shape_fails_at_registration(app, target, actual):
    class Get(Query[target]):
        pass

    with pytest.raises(QueryRegistrationError, match='does not match'):

        @app.queries(Get)
        def get() -> actual:
            raise AssertionError


def test_output_constraints_are_validated_before_caching(app):
    class Number(Query[Annotated[int, Field(gt=0)]]):
        pass

    results = iter([-1, 5])

    @app.queries(Number)
    async def number() -> int:
        return next(results)

    async def scenario():
        ex = app.finalize()()
        with pytest.raises(ValidationError):
            await ex.fetch(Number())
        assert await ex.fetch(Number()) == await ex.fetch(Number()) == 5

    asyncio.run(scenario())


def test_entity_validation_is_atomic(app):
    calls = []

    @app.queries
    async def users(q: _Users) -> dict[int, dict]:
        calls.append(q.ids)
        return {1: {'id': 1}, 2: {'id': 'invalid' if len(calls) == 1 else '2'}}

    async def scenario():
        ex = app.finalize()()
        with pytest.raises(ValidationError):
            await ex.fetch(_Users(ids={1, 2}))
        assert await ex.fetch(_Users(ids={1, 2})) == {1: _User(id=1), 2: _User(id=2)}
        assert calls == [{1, 2}, {1, 2}]

    asyncio.run(scenario())


def test_mixed_and_optional_resolve_rows_and_mapping_values(app):
    class Team(BaseModel):
        owner: Annotated[_User, Resolve(_Users)]

    class Page(Query[list[Team | None]]):
        pass

    class One(Query[Team | None]):
        found: bool

    class Lookup(EntityQuery[int, Team]):
        ids: frozenset[int]

    @app.queries
    async def users(q: _Users) -> dict[int, _User]:
        return {i: _User(id=i) for i in q.ids}

    @app.queries(Page)
    async def page() -> list[Team | None]:
        return [Team(owner=_User(id=1)), None, {'owner': 2}]

    @app.queries
    async def one(q: One) -> dict | None:
        return {'owner': 3} if q.found else None

    @app.queries
    async def lookup(q: Lookup) -> dict[int, dict]:
        return {i: {'owner': i} for i in q.ids}

    async def scenario():
        ex = app.finalize()()
        assert await ex.fetch(Page()) == [Team(owner=_User(id=1)), None, Team(owner=_User(id=2))]
        assert await ex.fetch(One(found=True)) == Team(owner=_User(id=3))
        assert await ex.fetch(One(found=False)) is None
        assert await ex.fetch(Lookup(ids={4})) == {4: Team(owner=_User(id=4))}

    asyncio.run(scenario())


def test_output_specialization_follows_query_families(app):
    class Page[T](Query[list[T]]):
        pass

    class Users(Page[_User]):
        pass

    class Index[V, K](Query[dict[K, V]]):
        pass

    class Empty(Query[None]):
        pass

    @app.queries(Users)
    async def users() -> list[dict]:
        return [{'id': 1}]

    @app.queries(Index[str, int])
    async def index() -> dict[int, str]:
        return {1: 'v'}

    @app.queries(Empty)
    async def nothing() -> None:
        return None

    async def scenario():
        ex = app.finalize()()
        assert await ex.fetch(Users()) == [_User(id=1)]
        assert await ex.fetch(Index[str, int]()) == {1: 'v'}
        assert await ex.fetch(Empty()) is None

    asyncio.run(scenario())


def test_unbound_output_rejected_at_registration(app):
    class Unbound(Query):
        pass

    with pytest.raises(QueryRegistrationError, match='concrete Query'):

        @app.queries(Unbound)
        async def unknown() -> int:
            return 1


def test_nested_constraints_apply_to_outputs_after_annotation_matching(app):
    positive = Annotated[int, Field(gt=0)]

    class Counts(Query[dict[str, list[positive | None]]]):
        pass

    @app.queries(Counts)
    async def counts() -> dict[str, list[int | None]]:
        return {'total': [None, -1]}

    with pytest.raises(ValidationError) as caught:
        asyncio.run(app.finalize()().fetch(Counts()))
    assert caught.value.errors()[0]['loc'] == ('total', 1)


def test_typed_dict_backport_can_supply_constrained_model_rows(app):
    from typing_extensions import TypedDict as BackportTypedDict

    class Raw(BackportTypedDict):
        id: str

    class Page(Query[list[Annotated[_User, Field(description='Member')]]]):
        pass

    @app.queries(Page)
    async def rows() -> list[Raw]:
        return [{'id': '23'}]

    assert asyncio.run(app.finalize()().fetch(Page())) == [_User(id=23)]


def test_nested_constraint_matching_preserves_key_and_value_types(app):
    positive = Annotated[int, Field(gt=0)]

    class Counts(Query[dict[str, list[positive | None]]]):
        pass

    with pytest.raises(QueryRegistrationError, match='does not match'):

        @app.queries(Counts)
        async def counts() -> dict[int, list[str | None]]:
            raise AssertionError


def test_annotation_matching_preserves_literal_types(app):
    from typing import Literal

    class Flag(Query[Literal[1]]):
        pass

    with pytest.raises(QueryRegistrationError, match='does not match'):

        @app.queries(Flag)
        async def flag() -> Literal[True]:
            return True


def test_pydantic_generic_output_inside_query_family_retains_type_and_metadata(app):
    class Envelope[T](BaseModel):
        value: T

    class Batch[T](Query[Annotated[list[Envelope[T]], Field(min_length=1)]]):
        pass

    class Get(Batch[int]):
        pass

    attempts = iter([[], [{'value': 'invalid'}], [{'value': '123'}]])

    @app.queries(Get)
    async def get() -> list[dict]:
        return next(attempts)

    async def run():
        ex = app.finalize()()
        with pytest.raises(ValidationError):
            await ex.fetch(Get())
        with pytest.raises(ValidationError) as caught:
            await ex.fetch(Get())
        assert caught.value.errors()[0]['loc'] == (0, 'value')
        result = await ex.fetch(Get())
        assert isinstance(result[0], Envelope[int])
        assert result[0].value == 123

    asyncio.run(run())
    assert Get.model_fields == {}


def test_pydantic_generic_output_supports_reordered_type_parameters(app):
    class Index[K, V](BaseModel):
        values: dict[K, V]

    class Fetch[V, K](Query[Index[K, V]]):
        pass

    class Get(Fetch[str, int]):
        pass

    @app.queries(Get)
    async def get() -> Index[int, str]:
        return Index[int, str](values={1: 'one'})

    assert asyncio.run(app.finalize()().fetch(Get())).values == {1: 'one'}


def test_partially_specialized_collections_are_not_concrete_queries(app):
    from typing import TypeVar

    item = TypeVar('item')
    with pytest.raises(QueryRegistrationError, match='concrete Query'):

        @app.queries(Query[list[item]])
        async def unbound() -> list[item]:
            return []
