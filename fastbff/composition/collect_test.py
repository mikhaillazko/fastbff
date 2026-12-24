"""Collection reads completed child values by declared names in response order."""

from typing import Annotated
from typing import NewType
from typing import TypedDict

import pytest
from pydantic import BaseModel
from pydantic import Field

from fastbff import Ancestor
from fastbff import Collect
from fastbff import Derive
from fastbff import EntityQuery
from fastbff import Query
from fastbff import Resolve
from fastbff import ResolveError
from fastbff import ResolveRegistrationError
from fastbff.resolve import classify_render


class _Row(TypedDict):
    name: str
    groups: list[dict]


class _Read(Query[list[_Row]]):
    pass


def _describe(team: str, title: str) -> str:
    return f'{team} / {title}'


class _Ticket(BaseModel):
    team: Annotated[str, Ancestor('name')] = Field(exclude=True)
    label: Annotated[str, Derive(_describe)] = Field(validation_alias='description')
    title: str
    tags: list[str] | None = None


class _Sprint(BaseModel):
    tickets: list[_Ticket] | None


def _unique(tags: list[str]) -> int:
    return len(set(tags))


class _Team(BaseModel, extra='forbid'):
    unique_tags: Annotated[int, Derive(_unique)]
    labels: Annotated[list[str], Collect('sprints.tickets.label')] = Field(alias='names')
    tags: Annotated[list[str], Collect('sprints.tickets.tags')] = Field(exclude=True)
    name: str
    sprints: list[_Sprint] = Field(validation_alias='groups')


@pytest.fixture()
def team_view(app):
    ready = _Ticket(team='Green', description='Green / Ready', title='Ready', tags=['api'])

    @app.queries(_Read)
    async def read() -> list[_Row]:
        return [
            {
                'name': 'Green',
                'groups': [
                    {'tickets': [{'title': 'Fix', 'tags': ['ui', 'api']}, {'title': 'Test'}]},
                    {'tickets': None},
                    {'tickets': [ready]},
                ],
            },
            {'name': 'Blue', 'groups': [{'tickets': []}]},
        ]

    return app.project(_Read, into=_Team)


@pytest.mark.anyio
async def test_collect_preserves_order_duplicates_and_null_boundaries_per_parent(team_view):
    # Arrange
    executor = team_view.provider()

    # Act
    green, blue = await team_view.fetch(executor, _Read())
    payload = green.model_dump(by_alias=True)

    # Assert
    assert payload['names'] == ['Green / Fix', 'Green / Test', 'Green / Ready']
    assert green.tags == ['ui', 'api', 'api'] and 'tags' not in payload
    assert green.unique_tags == 2
    assert blue.tags == blue.labels == [] and blue.unique_tags == 0


def test_collect_exposes_paths_but_never_selects_extra_columns(team_view):
    # Arrange
    wanted = ('name', 'groups')

    # Act
    plan = team_view.explain()
    read = plan.to_dict()['queries'][0]
    paths = {op['field']: op['path'] for op in read['derivations'] if op['path']}
    fields = [op['field'] for op in read['derivations']]

    # Assert
    assert read['columns'] == wanted
    assert paths == {'labels': 'sprints.tickets.label', 'tags': 'sprints.tickets.tags'}
    assert fields.index('tags') < fields.index('unique_tags')
    assert 'labels <- collect(sprints.tickets.label)' in str(plan)


@pytest.mark.anyio
async def test_collect_through_a_resolved_list_uses_the_validated_models_without_extra_io(app):
    # Arrange
    calls = []

    class _Person(BaseModel):
        name: str

    class _People(EntityQuery[int, list[_Person]]):
        ids: frozenset[int]

    class _Household(BaseModel):
        members: Annotated[list[_Person], Resolve(_People)]
        names: Annotated[list[str], Collect('members.name')]

    class _Get(Query[list[_Household]]):
        pass

    @app.queries
    async def people(q: _People) -> dict[int, list[dict]]:
        calls.append(q.ids)
        return {2: [{'name': 'Lee'}, {'name': 'Sam'}]}

    @app.queries(_Get)
    async def read() -> list[dict]:
        return [{'members': 2}, {'members': 3}]

    executor = app.executor_for(_Get)()

    # Act
    result = await executor.fetch(_Get())

    # Assert
    assert [item.names for item in result] == [['Lee', 'Sam'], []]
    assert calls == [{2, 3}]


@pytest.mark.anyio
@pytest.mark.parametrize('occurrences', [1, 2])
async def test_raw_one_shot_collections_replay_for_two_readers_and_validation(app, occurrences):
    # Arrange
    class _Group(BaseModel):
        labels: list[str] = Field(validation_alias='tags')

    class _Result(BaseModel):
        groups: list[_Group]
        first: Annotated[list[str], Collect('groups.labels')]
        second: Annotated[list[str], Collect('groups.labels')]

    class _Get(Query[_Result]):
        pass

    tags = iter(['first', 'second'])
    group = {'tags': tags}

    @app.queries(_Get)
    async def read() -> dict:
        return {'groups': iter([group] * occurrences)}

    executor = app.executor_for(_Get)()

    # Act
    item = await executor.fetch(_Get())

    # Assert
    assert item.first == item.second == ['first', 'second'] * occurrences
    assert [child.labels for child in item.groups] == [['first', 'second']] * occurrences
    assert group['tags'] is tags


@pytest.mark.parametrize('bad', ['', 'ticket', 'ticket.', 'ticket..name', 'children[0].owner', 1])
def test_malformed_paths_are_rejected(bad):
    # Arrange
    marker = Collect

    # Act
    with pytest.raises(ResolveRegistrationError) as error:
        marker(bad)

    # Assert
    error.match('descendant field path')


@pytest.mark.parametrize(
    ('path', 'output', 'message'),
    [
        ('group.unknown', list[str], 'missing field'),
        ('group.name.lower', list[str], 'non-model'),
        ('group.name', str, 'collection type'),
    ],
)
def test_invalid_collection_plans_fail_before_loading(path, output, message):
    # Arrange
    class _Group(BaseModel):
        name: str

    class _Result(BaseModel):
        group: _Group
        names: Annotated[output, Collect(path)]

    # Act
    with pytest.raises(ResolveRegistrationError) as error:
        classify_render(_Result)

    # Assert
    error.match(message)


@pytest.mark.anyio
@pytest.mark.parametrize(('raw', 'message'), [('wrong', 'collection'), ([42], 'row')])
async def test_malformed_rows_include_path_context(app, raw, message):
    # Arrange
    class _Group(BaseModel):
        label: str

    class _Result(BaseModel):
        groups: list[_Group]
        names: Annotated[list[str], Collect('groups.label')]

    class _Get(Query[_Result]):
        pass

    @app.queries(_Get)
    async def read() -> dict:
        return {'groups': raw}

    executor = app.executor_for(_Get)()

    # Act
    with pytest.raises(ResolveError) as error:
        await executor.fetch(_Get())

    # Assert
    error.match(message)
    assert 'While collecting _Result.names from groups.label.' in error.value.__notes__


class _Forward(BaseModel):
    children: list['_LateChild']
    labels: Annotated[list[str], Collect('children.label')]


class _LateChild(BaseModel):
    label: str


@pytest.mark.anyio
async def test_collect_resolves_postponed_child_types(app):
    # Arrange
    class _Get(Query[_Forward]):
        pass

    @app.queries(_Get)
    async def read() -> dict:
        return {'children': [{'label': 'ready'}]}

    executor = app.executor_for(_Get)()

    # Act
    item = await executor.fetch(_Get())

    # Assert
    assert item.labels == ['ready']


def test_collect_and_derive_participate_in_the_same_cycle_check():
    # Arrange
    def children(labels: list[str]) -> list[_LateChild]:
        return [_LateChild(label=name) for name in labels]

    class _Loop(BaseModel):
        items: Annotated[list[_LateChild], Derive(children)]
        labels: Annotated[list[str], Collect('items.label')]

    # Act
    with pytest.raises(ResolveRegistrationError) as error:
        classify_render(_Loop)

    # Assert
    error.match('Cyclic.*items.*labels.*items')


@pytest.mark.parametrize('many', [False, True])
def test_collect_cannot_relabel_descendants_with_an_unrelated_semantic_id(many):
    # Arrange
    team_id = NewType('TeamId', int)
    owner_id = NewType('OwnerId', int)

    class _TicketRow(BaseModel):
        team: list[team_id] | None if many else team_id

    class _Board(BaseModel):
        tickets: list[_TicketRow]
        owners: Annotated[list[owner_id], Collect('tickets.team')]

    # Act
    with pytest.raises(ResolveRegistrationError) as error:
        classify_render(_Board)

    # Assert
    error.match(r'_Board.owners.*OwnerId.*tickets.team.*TeamId')
