"""Output validation is independent of relation planning and happens before caching."""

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


@pytest.mark.anyio
async def test_plain_mapping_becomes_a_dto(app):
    # Arrange
    class _Get(Query[_User]):
        pass

    @app.queries(_Get)
    async def get() -> Mapping[str, str]:
        return {'id': '5'}

    executor = app.finalize()()

    # Act
    user = await executor.fetch(_Get())

    # Assert
    assert user == _User(id=5)


@pytest.mark.parametrize(('empty', 'expected'), [(False, [_User(id=1)]), (True, None)])
@pytest.mark.anyio
async def test_optional_list_converts_typed_rows(app, empty, expected):
    # Arrange
    class _Raw(TypedDict):
        id: str

    class _Page(Query[list[_User] | None]):
        empty: bool

    @app.queries
    async def page(query: _Page) -> list[_Raw] | None:
        return None if query.empty else [{'id': '1'}]

    executor = app.finalize()()

    # Act
    result = await executor.fetch(_Page(empty=empty))

    # Assert
    assert result == expected


@pytest.mark.parametrize(
    'target,actual',
    [(int, dict), (_User, list[dict]), (list[_User], dict), (list[int], list[dict]), (_User, dict | None)],
)
def test_bad_row_shape_fails_at_registration(app, target, actual):
    # Arrange
    class Get(Query[target]):
        pass

    def get() -> actual:
        raise AssertionError

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.queries(Get)(get)

    # Assert
    exc_info.match('does not match')


@pytest.mark.anyio
async def test_output_constraints_are_validated_before_caching(app):
    # Arrange
    class Number(Query[Annotated[int, Field(gt=0)]]):
        pass

    results = iter([-1, 5])

    @app.queries(Number)
    async def number() -> int:
        return next(results)

    executor = app.finalize()()

    # Act
    with pytest.raises(ValidationError):
        await executor.fetch(Number())
    retry = await executor.fetch(Number())
    cached = await executor.fetch(Number())

    # Assert
    assert retry == cached == 5


@pytest.mark.anyio
async def test_entity_validation_is_atomic(app):
    # Arrange
    calls = []

    @app.queries
    async def users(q: _Users) -> dict[int, dict]:
        calls.append(q.ids)
        return {1: {'id': 1}, 2: {'id': 'invalid' if len(calls) == 1 else '2'}}

    executor = app.finalize()()
    query = _Users(ids={1, 2})

    # Act
    with pytest.raises(ValidationError):
        await executor.fetch(query)
    retry = await executor.fetch(query)

    # Assert
    assert retry == {1: _User(id=1), 2: _User(id=2)}
    assert calls == [{1, 2}, {1, 2}]


class _Team(BaseModel):
    owner: Annotated[_User, Resolve(_Users)]


@pytest.fixture()
def app_with_users(app):

    @app.queries
    async def users(q: _Users) -> dict[int, _User]:
        return {i: _User(id=i) for i in q.ids}

    return app


@pytest.mark.anyio
async def test_resolve_mixed_models_nulls_and_raw_rows(app_with_users):
    # Arrange
    class _Page(Query[list[_Team | None]]):
        pass

    @app_with_users.queries(_Page)
    async def page() -> list[_Team | None]:
        return [_Team(owner=_User(id=1)), None, {'owner': 2}]

    executor = app_with_users.finalize()()

    # Act
    result = await executor.fetch(_Page())

    # Assert
    assert result == [_Team(owner=_User(id=1)), None, _Team(owner=_User(id=2))]


@pytest.mark.parametrize(('found', 'expected'), [(True, _Team(owner=_User(id=3))), (False, None)])
@pytest.mark.anyio
async def test_resolve_optional_row(app_with_users, found, expected):
    # Arrange
    class _One(Query[_Team | None]):
        found: bool

    @app_with_users.queries
    async def one(q: _One) -> dict | None:
        return {'owner': 3} if q.found else None

    executor = app_with_users.finalize()()

    # Act
    result = await executor.fetch(_One(found=found))

    # Assert
    assert result == expected


@pytest.mark.anyio
async def test_resolve_entity_mapping_values(app_with_users):
    # Arrange
    class _Lookup(EntityQuery[int, _Team]):
        ids: frozenset[int]

    @app_with_users.queries
    async def lookup(q: _Lookup) -> dict[int, dict]:
        return {i: {'owner': i} for i in q.ids}

    executor = app_with_users.finalize()()

    # Act
    result = await executor.fetch(_Lookup(ids={4}))

    # Assert
    assert result == {4: _Team(owner=_User(id=4))}


@pytest.mark.anyio
async def test_query_subclass_specializes_list_items(app):
    # Arrange
    class _Page[T](Query[list[T]]):
        pass

    class _UserPage(_Page[_User]):
        pass

    @app.queries(_UserPage)
    async def users() -> list[dict]:
        return [{'id': 1}]

    executor = app.finalize()()

    # Act
    result = await executor.fetch(_UserPage())

    # Assert
    assert result == [_User(id=1)]


@pytest.mark.anyio
async def test_query_family_specializes_mapping_keys_and_values(app):
    # Arrange
    class _Index[V, K](Query[dict[K, V]]):
        pass

    @app.queries(_Index[str, int])
    async def index() -> dict[int, str]:
        return {1: 'v'}

    executor = app.finalize()()

    # Act
    result = await executor.fetch(_Index[str, int]())

    # Assert
    assert result == {1: 'v'}


@pytest.mark.anyio
async def test_query_can_return_none(app):
    # Arrange
    class _Empty(Query[None]):
        pass

    @app.queries(_Empty)
    async def nothing() -> None:
        return None

    executor = app.finalize()()

    # Act
    result = await executor.fetch(_Empty())

    # Assert
    assert result is None


def test_unbound_output_rejected_at_registration(app):
    # Arrange
    class Unbound(Query):
        pass

    async def unknown() -> int:
        return 1

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.queries(Unbound)(unknown)

    # Assert
    exc_info.match('concrete Query')


@pytest.mark.anyio
async def test_nested_constraints_apply_to_outputs_after_annotation_matching(app):
    # Arrange
    positive = Annotated[int, Field(gt=0)]

    class Counts(Query[dict[str, list[positive | None]]]):
        pass

    @app.queries(Counts)
    async def counts() -> dict[str, list[int | None]]:
        return {'total': [None, -1]}

    executor = app.finalize()()

    # Act
    with pytest.raises(ValidationError) as caught:
        await executor.fetch(Counts())

    # Assert
    assert caught.value.errors()[0]['loc'] == ('total', 1)


@pytest.mark.anyio
async def test_typed_dict_backport_can_supply_constrained_model_rows(app):
    # Arrange
    from typing_extensions import TypedDict as BackportTypedDict

    class Raw(BackportTypedDict):
        id: str

    class Page(Query[list[Annotated[_User, Field(description='Member')]]]):
        pass

    @app.queries(Page)
    async def rows() -> list[Raw]:
        return [{'id': '23'}]

    executor = app.finalize()()

    # Act
    result = await executor.fetch(Page())

    # Assert
    assert result == [_User(id=23)]


def test_nested_constraint_matching_preserves_key_and_value_types(app):
    # Arrange
    positive = Annotated[int, Field(gt=0)]

    class Counts(Query[dict[str, list[positive | None]]]):
        pass

    async def counts() -> dict[int, list[str | None]]:
        raise AssertionError

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.queries(Counts)(counts)

    # Assert
    exc_info.match('does not match')


def test_annotation_matching_preserves_literal_types(app):
    # Arrange
    from typing import Literal

    class Flag(Query[Literal[1]]):
        pass

    async def flag() -> Literal[True]:
        return True

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.queries(Flag)(flag)

    # Assert
    exc_info.match('does not match')


@pytest.mark.anyio
async def test_pydantic_generic_output_inside_query_family_retains_type_and_metadata(app):
    # Arrange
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

    executor = app.finalize()()

    # Act
    with pytest.raises(ValidationError) as empty:
        await executor.fetch(Get())
    with pytest.raises(ValidationError) as invalid:
        await executor.fetch(Get())
    result = await executor.fetch(Get())

    # Assert
    assert empty.value.errors()[0]['type'] == 'too_short'
    assert invalid.value.errors()[0]['loc'] == (0, 'value')
    assert isinstance(result[0], Envelope[int])
    assert result[0].value == 123
    assert Get.model_fields == {}


@pytest.mark.anyio
async def test_pydantic_generic_output_supports_reordered_type_parameters(app):
    # Arrange
    class Index[K, V](BaseModel):
        values: dict[K, V]

    class Fetch[V, K](Query[Index[K, V]]):
        pass

    class Get(Fetch[str, int]):
        pass

    @app.queries(Get)
    async def get() -> Index[int, str]:
        return Index[int, str](values={1: 'one'})

    executor = app.finalize()()

    # Act
    result = await executor.fetch(Get())

    # Assert
    assert result.values == {1: 'one'}


def test_partially_specialized_collections_are_not_concrete_queries(app):
    # Arrange
    from typing import TypeVar

    item = TypeVar('item')

    async def unbound() -> list[item]:
        return []

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.queries(Query[list[item]])(unbound)

    # Assert
    exc_info.match('concrete Query')
