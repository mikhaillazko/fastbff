"""A collection of values can be the result of a single lookup."""

from collections.abc import Mapping
from typing import Annotated
from typing import NewType
from typing import TypedDict

import pytest
from pydantic import BaseModel
from pydantic import Field

from fastbff import EntityQuery
from fastbff import Query
from fastbff import Resolve
from fastbff import ResolveRegistrationError
from fastbff import profile

ProfileId = NewType('ProfileId', int)


class _Person(BaseModel):
    name: str


class _Families(EntityQuery[ProfileId, list[_Person]]):
    ids: frozenset[ProfileId]


class _Row(TypedDict):
    profile_id: ProfileId | None
    other_ids: list[ProfileId]


class _Rows(Query[list[_Row]]):
    pass


class _Profile(BaseModel):
    people: Annotated[list[_Person], Resolve(_Families)] = Field(validation_alias='profile_id')
    others: Annotated[list[list[_Person]], Resolve(_Families)] = Field(validation_alias='other_ids')


@pytest.fixture()
def families(app):
    calls = []

    @app.queries
    async def families(q: _Families) -> dict[ProfileId, list[_Person]]:
        calls.append(q.ids)
        return {
            1: [_Person(name='Sam'), _Person(name='Lee')],
            2: [],
        }

    @app.queries(_Rows)
    async def rows() -> list[_Row]:
        return [
            {'profile_id': 1, 'other_ids': [2, 1, 3, 1]},
            {'profile_id': 1, 'other_ids': []},
            {'profile_id': 3, 'other_ids': []},
            {'profile_id': None, 'other_ids': []},
        ]

    return calls


@pytest.mark.anyio
async def test_grouped_and_individual_lookups_share_a_batch_without_flattening(app, families):
    # Arrange
    view = app.project(_Rows, into=_Profile)
    people = [_Person(name='Sam'), _Person(name='Lee')]

    # Act
    with profile() as trace:
        result = await view.fetch(view.provider(), _Rows())

    # Assert
    assert [row.people for row in result] == [people, people, [], []]
    assert result[0].others == [[], people, people]
    assert families == [{1, 2, 3}]
    assert trace.calls_for(_Families) == 1


def test_plan_distinguishes_grouped_results_from_many_input_keys(app, families):
    # Arrange
    view = app.project(_Rows, into=_Profile)

    # Act
    plan = view.explain()
    grouped, many = plan.queries[-1].fields
    exported = plan.to_dict()

    # Assert
    assert grouped.collection and not grouped.many_keys
    assert many.collection and many.many_keys
    assert 'one key' in str(plan)
    assert exported['queries'][-1]['fields'][0]['many_keys'] is False
    assert families == []


@pytest.mark.anyio
async def test_discovery_matches_the_whole_group_value_for_a_scalar_id(app, families):
    # Arrange
    class _Inferred(BaseModel):
        people: list[_Person] = Field(validation_alias='profile_id')
        others: list[list[_Person]] = Field(validation_alias='other_ids')

    view = app.project(_Rows, into=_Inferred, via=(_Families,))

    # Act
    result = await view.fetch(view.provider(), _Rows())
    fields = view.explain().queries[-1].fields

    # Assert
    assert [person.name for person in result[0].people] == ['Sam', 'Lee']
    assert len(result[0].others) == 3
    assert all(field.inferred for field in fields)


@pytest.mark.anyio
async def test_typed_callable_returns_a_bucket_for_each_key(app):
    # Arrange
    calls = []

    async def names(ids: frozenset[int]) -> Mapping[int, list[str]]:
        calls.append(ids)
        return {key: ['first', 'second'] for key in ids}

    class _View(BaseModel):
        names_for_id: Annotated[list[str], Resolve(resolver=names)] = Field(default_factory=lambda: ['default'])

    class _Read(Query[list[_View]]):
        pass

    @app.queries(_Read)
    async def read() -> list[dict]:
        return [{'names_for_id': 2}, {'names_for_id': 2}, {}]

    # Act
    result = await app.executor_for(_Read)().fetch(_Read())

    # Assert
    assert [row.names_for_id for row in result] == [['first', 'second'], ['first', 'second'], ['default']]
    assert calls == [{2}]


def test_declared_many_keys_cannot_feed_a_single_group(app, families):
    # Arrange
    class _Wrong(BaseModel):
        others: Annotated[list[_Person], Resolve(_Families)] = Field(validation_alias='other_ids')

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        app.project(_Rows, into=_Wrong)

    # Assert
    exc_info.match(r'_Wrong.others.*collection')
    assert families == []


@pytest.mark.anyio
@pytest.mark.parametrize('use_resolver', [False, True])
async def test_tuple_of_semantic_ids_can_be_one_composite_key(app, use_resolver):
    # Arrange
    class _Pairs(EntityQuery[tuple[ProfileId, ...], str]):
        ids: frozenset[tuple[ProfileId, ...]]

    class _PairRow(TypedDict):
        pair: tuple[ProfileId, ...]

    class _ReadPair(Query[_PairRow]):
        pass

    async def labels(ids: frozenset[tuple[ProfileId, ...]]) -> dict[tuple[ProfileId, ...], str]:
        return {key: '-'.join(map(str, key)) for key in ids}

    @app.queries
    async def pairs(q: _Pairs) -> dict[tuple[ProfileId, ...], str]:
        return await labels(q.ids)

    @app.queries(_ReadPair)
    async def read_pair() -> _PairRow:
        return {'pair': (ProfileId(1), ProfileId(2))}

    marker = Resolve(resolver=labels) if use_resolver else Resolve(_Pairs)

    class _PairView(BaseModel):
        pair: Annotated[str, marker]

    # Act
    view = app.project(_ReadPair, into=_PairView)
    result = await view.fetch(view.provider(), _ReadPair())

    # Assert
    assert result.pair == '1-2'


@pytest.mark.anyio
async def test_relations_inside_grouped_rows_batch_across_all_buckets(app):
    # Arrange
    calls = []

    class _Names(EntityQuery[int, str]):
        ids: frozenset[int]

    class _Member(BaseModel):
        name: Annotated[str, Resolve(_Names)]

    class _Members(EntityQuery[int, list[_Member]]):
        ids: frozenset[int]

    @app.queries
    async def names(q: _Names) -> dict[int, str]:
        calls.append(q.ids)
        return {key: f'name-{key}' for key in q.ids}

    @app.queries
    async def members(q: _Members) -> dict[int, list[dict]]:
        return {1: [{'name': 7}], 2: [], 3: [{'name': 7}, {'name': 8}]}

    # Act
    result = await app.executor_for(_Members)().fetch(_Members(ids=frozenset({1, 2, 3})))

    # Assert
    assert calls == [{7, 8}]
    assert result[2] == []
    assert [person.name for person in result[3]] == ['name-7', 'name-8']
