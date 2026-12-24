"""Ancestor values are bound per occurrence, across the compiled response graph."""

from typing import Annotated
from typing import NewType
from typing import TypedDict

import pytest
from pydantic import BaseModel
from pydantic import Field

from fastbff import Ancestor
from fastbff import Derive
from fastbff import EntityQuery
from fastbff import FastBFF
from fastbff import Query
from fastbff import Resolve
from fastbff import ResolveRegistrationError
from fastbff import SourceSelection
from fastbff.resolve import classify_render


class _TicketRow(TypedDict):
    title: str


class _SprintRow(TypedDict):
    tickets: list[_TicketRow]


class _TeamRow(TypedDict):
    team_name: str
    sprints: list[_SprintRow]


class _Teams(Query[list[_TeamRow]]):
    pass


def _caption(team: str, title: str) -> str:
    return f'{team} / {title}'


class _Ticket(BaseModel, extra='forbid'):
    title: str
    team: Annotated[str, Ancestor('name')] = Field(exclude=True)
    label: Annotated[str, Derive(_caption)]


class _Sprint(BaseModel):
    tickets: list[_Ticket]


def _labels(sprints: list[_Sprint]) -> list[str]:
    return [ticket.label for sprint in sprints for ticket in sprint.tickets]


class _Team(BaseModel):
    name: str = Field(validation_alias='team_name')
    labels: Annotated[list[str], Derive(_labels)]
    sprints: list[_Sprint]


@pytest.fixture()
def teams(app):
    selected = []
    shared = {'title': 'Fix', 'team': 'spoofed'}

    @app.queries(_Teams)
    async def read(selection: SourceSelection) -> list[_TeamRow]:
        selected.append(selection.columns)
        return [
            {'team_name': 'Blue', 'sprints': [{'tickets': [shared]}]},
            {'team_name': 'Red', 'sprints': [{'tickets': [shared, {'title': 'Review'}]}]},
            {'team_name': 'Gold', 'sprints': []},
        ]

    return app.project(_Teams, into=_Team), shared, selected


@pytest.mark.anyio
async def test_grandchildren_inherit_by_path_and_feed_typed_aggregates(teams):
    # Arrange
    detail, shared, selected = teams

    # Act
    results = await detail.fetch(detail.provider(), _Teams())
    first_ticket = results[0].sprints[0].tickets[0].model_dump()

    # Assert
    assert [row.labels for row in results] == [['Blue / Fix'], ['Red / Fix', 'Red / Review'], []]
    assert first_ticket == {'title': 'Fix', 'label': 'Blue / Fix'}
    assert selected == [('team_name', 'sprints')]
    assert shared == {'title': 'Fix', 'team': 'spoofed'}


def test_inherited_field_in_plan_has_no_extra_loader_or_raw_column(teams):
    # Arrange
    detail, _, selected = teams

    # Act
    plan = detail.explain()
    fields = plan.to_dict()['queries'][0]['fields']
    inputs = [(item['field'], item['source']) for item in fields if item['inherited']]

    # Assert
    assert inputs == [('team', 'name')]
    assert '_Ticket.team <- ancestor.name' in str(plan)
    assert selected == []


@pytest.mark.anyio
@pytest.mark.parametrize('parallel', [False, True])
async def test_nearest_resolved_value_wins_over_a_more_distant_ancestor(parallel):
    # Arrange
    class _Names(EntityQuery[int, str]):
        ids: frozenset[int]

    class _Office(BaseModel):
        name: Annotated[str, Resolve(_Names, source='id')]
        tickets: list[_Ticket]

    class _Company(BaseModel):
        name: str
        offices: list[_Office]

    class _Read(Query[_Company]):
        pass

    bff = FastBFF(parallel=parallel)

    @bff.queries
    async def names(q: _Names) -> dict[int, str]:
        return {key: f'office-{key}' for key in q.ids}

    @bff.queries(_Read)
    async def read() -> dict:
        return {'name': 'company', 'offices': [{'id': 8, 'tickets': [{'title': 'Task'}]}]}

    executor = bff.executor_for(_Read)()

    # Act
    company = await executor.fetch(_Read())

    # Assert
    assert company.offices[0].tickets[0].label == 'office-8 / Task'


def test_required_ancestor_must_be_available_on_every_path():
    # Arrange
    class _Group(BaseModel):
        under_team: _Team
        without_team: _Sprint

    # Act
    with pytest.raises(ResolveRegistrationError) as error:
        classify_render(_Group)

    # Assert
    error.match('_Ticket.team.*ancestor.*name.*_Group')


def test_cannot_inherit_a_calculation_that_waits_for_the_child():
    # Arrange
    class _Circular(BaseModel):
        name: Annotated[str, Derive(lambda tickets: str(len(tickets)))]
        tickets: list[_Ticket]

    # Act
    with pytest.raises(ResolveRegistrationError) as error:
        classify_render(_Circular)

    # Assert
    error.match('_Ticket.team.*_Circular.name.*children')


@pytest.mark.anyio
async def test_parent_collection_can_supply_multiple_children_without_consuming_the_source(app):
    # Arrange
    class _Names(EntityQuery[int, str]):
        ids: frozenset[int]

    class _Child(BaseModel):
        ids: Annotated[list[int], Ancestor()]
        names: Annotated[list[str], Resolve(_Names, source='ids')] = Field(default_factory=list)

    class _Parent(BaseModel):
        ids: list[int]
        children: list[_Child]

    class _Read(Query[_Parent]):
        pass

    batches = []

    @app.queries
    async def names(q: _Names) -> dict[int, str]:
        batches.append(q.ids)
        return {key: str(key) for key in q.ids}

    @app.queries(_Read)
    async def read() -> dict:
        return {'ids': iter([2, 1, 2]), 'children': [{'ids': [99]}, {}]}

    executor = app.executor_for(_Read)()

    # Act
    result = await executor.fetch(_Read())

    # Assert
    assert result.ids == [2, 1, 2]
    assert [item.ids for item in result.children] == [result.ids, result.ids]
    assert [item.names for item in result.children] == [['2', '1', '2'], ['2', '1', '2']]
    assert batches == [{1, 2}]


class _Node(BaseModel):
    name: str
    parent_name: Annotated[str | None, Ancestor('name')] = None
    children: list['_Node'] = Field(default_factory=list)


@pytest.mark.anyio
async def test_recursive_root_uses_its_default_and_skips_the_inherited_column(app):
    # Arrange
    class _Row(TypedDict):
        name: str
        children: list[dict]

    class _Read(Query[_Row]):
        pass

    @app.queries(_Read)
    async def read() -> _Row:
        return {'name': 'root', 'children': [{'name': 'folder', 'children': [{'name': 'leaf'}]}]}

    view = app.project(_Read, into=_Node)

    # Act
    result = await view.fetch(view.provider(), _Read())
    columns = view.explain().queries[0].columns

    # Assert
    assert columns == ('name', 'children')
    assert result.parent_name is None
    assert result.children[0].parent_name == 'root'
    assert result.children[0].children[0].parent_name == 'folder'


@pytest.mark.anyio
async def test_missing_nearest_value_uses_the_child_default_and_ignores_forged_inputs(app):
    # Arrange
    class _Leaf(BaseModel, populate_by_name=True, extra='allow'):
        tag: Annotated[str, Ancestor('label')] = Field(default='default', validation_alias='tagAlias')

    class _Middle(BaseModel):
        label: str = 'middle'
        leaf: _Leaf

    class _Root(BaseModel):
        label: str
        group: _Middle

    class _Read(Query[_Root]):
        pass

    @app.queries(_Read)
    async def read() -> dict:
        return {'label': 'root', 'group': {'leaf': {'tag': 'forged', 'tagAlias': 'forged'}}}

    executor = app.executor_for(_Read)()

    # Act
    result = await executor.fetch(_Read())

    # Assert
    assert result.group.leaf.model_dump() == {'tag': 'default'}
    assert result.group.leaf.model_fields_set == set()


@pytest.mark.parametrize('bad', ['', 2, 'parent.name'])
def test_ancestor_requires_a_field_name(bad):
    # Arrange
    marker = Ancestor

    # Act
    with pytest.raises(ResolveRegistrationError) as error:
        marker(bad)

    # Assert
    error.match('field name')


@pytest.mark.parametrize('many', [False, True])
def test_conflicting_semantic_ids_fail_before_inheriting(many):
    # Arrange
    parent_id = NewType('ParentId', int)
    other_id = NewType('OtherId', int)

    class _Leaf(BaseModel):
        parent: Annotated[list[other_id] if many else other_id, Ancestor('id')]

    class _Root(BaseModel):
        id: list[parent_id] if many else parent_id
        leaf: _Leaf

    # Act
    with pytest.raises(ResolveRegistrationError) as error:
        classify_render(_Root)

    # Assert
    error.match(r'_Leaf.parent.*OtherId.*_Root.id.*ParentId')


def test_inherited_semantic_ids_must_preserve_the_collection_shape():
    # Arrange
    team_id = NewType('TeamId', int)

    class _Leaf(BaseModel):
        team: Annotated[team_id, Ancestor('teams')]

    class _Root(BaseModel):
        teams: list[team_id]
        leaf: _Leaf

    # Act
    with pytest.raises(ResolveRegistrationError) as error:
        classify_render(_Root)

    # Assert
    error.match('_Leaf.team.*_Root.teams.*collection depth')


@pytest.mark.anyio
async def test_composite_ancestor_key_keeps_its_components_for_a_single_lookup(app):
    # Arrange
    team_id = NewType('TeamId', int)
    user_id = NewType('UserId', int)
    pair = tuple[team_id, user_id]
    batches = []

    class _Roles(EntityQuery[pair, str]):
        ids: frozenset[pair]

    class _Leaf(BaseModel):
        key: Annotated[pair, Ancestor()]
        role: Annotated[str, Resolve(_Roles, source='key')]

    class _Root(BaseModel):
        key: pair
        leaf: _Leaf

    class _Read(Query[_Root]):
        pass

    @app.queries
    async def roles(q: _Roles) -> dict[pair, str]:
        batches.append(q.ids)
        return dict.fromkeys(q.ids, 'admin')

    @app.queries(_Read)
    async def read() -> dict:
        return {'key': (1, 2), 'leaf': {}}

    executor = app.executor_for(_Read)()

    # Act
    result = await executor.fetch(_Read())

    # Assert
    assert result.leaf.role == 'admin'
    assert batches == [{(1, 2)}]


@pytest.mark.parametrize('many', [False, True])
def test_inherited_lookup_keys_are_checked_even_when_raw_children_are_untyped(app, many):
    # Arrange
    team_id = NewType('TeamId', int)
    user_id = NewType('UserId', int)

    class _Users(EntityQuery[user_id, str]):
        ids: frozenset[user_id]

    class _Leaf(BaseModel):
        key: Annotated[list[team_id] if many else team_id, Ancestor('team')]
        name: Annotated[list[str] if many else str, Resolve(_Users, source='key')]

    class _Root(BaseModel):
        team: list[team_id] if many else team_id
        leaf: _Leaf

    class _Read(Query[_Root]):
        pass

    @app.queries
    async def users(q: _Users) -> dict[user_id, str]:
        raise AssertionError

    @app.queries(_Read)
    async def read() -> dict:
        raise AssertionError

    # Act
    with pytest.raises(ResolveRegistrationError) as error:
        app.executor_for(_Read)

    # Assert
    error.match('_Leaf.name.*_Leaf.key.*TeamId.*_Users.*UserId')
