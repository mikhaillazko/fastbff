"""Combine compatible relations at one depth while keeping each branch's shape."""

import asyncio
from typing import Annotated

import pytest
from pydantic import BaseModel
from pydantic import Field
from pydantic import ValidationError

from fastbff import Ancestor
from fastbff import Collect
from fastbff import Derive
from fastbff import EntityQuery
from fastbff import FastBFF
from fastbff import Query
from fastbff import Resolve
from fastbff import ResolveError
from fastbff import ResolveEvent
from fastbff import profile
from fastbff.resolve import apply_render
from fastbff.resolve import classify_render
from fastbff.resolve import render


class _Owners(EntityQuery[int, str]):
    ids: frozenset[int]


class _Ticket(BaseModel, extra='forbid'):
    owner: Annotated[str, Resolve(_Owners, source='owner_id')]


class _Board(BaseModel):
    open: list[_Ticket]
    closed: list[_Ticket]


class _ReadBoard(Query[_Board]):
    pass


def _height(child_heights: list[int]) -> int:
    return 1 + max(child_heights, default=0)


class _Node(BaseModel):
    number: int
    parent: Annotated[int | None, Ancestor('number')] = None
    children: list['_Node']
    child_heights: Annotated[list[int], Collect('children.height')]
    height: Annotated[int, Derive(_height)]


@pytest.mark.anyio
async def test_raw_tree_traversal_does_not_depend_on_the_python_call_stack(query_executor):
    # Arrange
    plan = classify_render(_Node)
    depth = 1_100
    raw = {'number': depth, 'children': []}
    for i in reversed(range(depth)):
        raw = {'number': i, 'children': [raw]}

    # Act
    root = await apply_render(raw, plan, query_executor)
    leaf = root
    for _ in range(depth):
        leaf = leaf['children'][0]

    # Assert
    assert root['height'] == depth + 1
    assert leaf['parent'] == depth - 1
    assert leaf['height'] == 1
    assert 'height' not in raw


@pytest.fixture(params=[False, True], ids=['sequential', 'parallel'])
def board(request):
    bff = FastBFF(parallel=request.param)
    batches = []
    shared = {'owner_id': 2}
    raw = {'open': [{'owner_id': 1}, shared], 'closed': [shared, {'owner_id': 3}]}

    @bff.queries
    async def owners(q: _Owners) -> dict[int, str]:
        batches.append(q.ids)
        return {key: f'owner-{key}' for key in q.ids}

    @bff.queries(_ReadBoard)
    async def read() -> dict:
        return raw

    return bff.executor_for(_ReadBoard)(), raw, batches


@pytest.mark.anyio
async def test_two_lists_share_one_owner_lookup_and_preserve_both_paths(board):
    # Arrange
    executor, raw, batches = board

    # Act
    with profile() as trace:
        result = await executor.fetch(_ReadBoard())

    # Assert
    assert [ticket.owner for ticket in result.open] == ['owner-1', 'owner-2']
    assert [ticket.owner for ticket in result.closed] == ['owner-2', 'owner-3']
    assert raw['open'][1] is raw['closed'][0]
    assert raw['open'][1] == {'owner_id': 2}
    assert batches == [{1, 2, 3}]
    assert trace.calls_for(_Owners) == 1


@pytest.mark.anyio
@pytest.mark.parametrize('iterator', ['children', 'keys', 'calculation', 'ancestor'])
async def test_a_shared_iterator_can_be_read_under_two_parents(app, iterator):
    # Arrange
    def caption(team: str, tags: list[str]) -> str:
        return f'{team} / {", ".join(tags)}'

    class _Item(BaseModel):
        team: Annotated[str, Ancestor('name')]
        labels: Annotated[list[str], Ancestor()]
        owners: Annotated[list[str], Resolve(_Owners, source='ids')]
        label: Annotated[str, Derive(caption)]

    class _Team(BaseModel):
        name: str
        labels: list[str]
        tickets: list[_Item]

    @app.queries
    async def owners(q: _Owners) -> dict[int, str]:
        return {key: f'owner-{key}' for key in q.ids}

    def source(name, values):
        return iter(values) if iterator == name else values

    ticket = {'ids': source('keys', [4, 4]), 'tags': source('calculation', ['urgent'])}
    shared = {'tickets': source('children', [ticket]), 'labels': source('ancestor', ['active'])}
    rows = [dict(shared, name='Blue'), dict(shared, name='Red')]
    executor = app.executor_for(_Owners)()

    # Act
    results = await render(_Team, rows, executor)

    # Assert
    assert [len(row.tickets) for row in results] == [1, 1]
    assert [row.tickets[0].label for row in results] == ['Blue / urgent', 'Red / urgent']
    assert all(row.tickets[0].owners == ['owner-4', 'owner-4'] for row in results)
    assert all(row.tickets[0].labels == row.labels == ['active'] for row in results)


@pytest.mark.anyio
async def test_nested_iterator_failure_identifies_the_branch(query_executor):
    # Arrange
    def broken():
        yield 1
        raise LookupError('lost connection')

    def count(ids: list[int]) -> int:
        return len(ids)

    class _Totals(BaseModel):
        size: Annotated[int, Derive(count)]

    class _Summary(BaseModel):
        active: _Totals
        inactive: _Totals

    raw = {'active': {'ids': [2]}, 'inactive': {'ids': broken()}}

    # Act
    with pytest.raises(LookupError) as error:
        await render(_Summary, [raw], query_executor)

    # Assert
    error.match('lost connection')
    assert 'While resolving _Summary.inactive.' in error.value.__notes__
    assert 'While resolving _Summary.active.' not in error.value.__notes__


@pytest.mark.anyio
async def test_different_models_and_cardinalities_share_one_lookup(app):
    # Arrange
    batches = []

    class _Escalation(BaseModel):
        owner: Annotated[list[str], Resolve(_Owners)] = Field(validation_alias='ids')

    class _Queue(BaseModel):
        lead: _Ticket | None
        escalations: list[_Escalation] | None

    class _Read(Query[list[_Queue]]):
        pass

    @app.queries
    async def owners(q: _Owners) -> dict[int, str]:
        batches.append(q.ids)
        return {key: str(key) for key in q.ids if key != 4}

    @app.queries(_Read)
    async def read() -> list[dict]:
        return [
            {'lead': {'owner_id': '1'}, 'escalations': [{'ids': iter([2, None, 4, 1, 2])}]},
            {'lead': None, 'escalations': []},
            {'lead': _Ticket(owner='ready'), 'escalations': None},
        ]

    executor = app.executor_for(_Read)()

    # Act
    with profile() as trace:
        first, second, third = await executor.fetch(_Read())
    lead_fetches = trace.queries_for(_Ticket, 'owner')
    list_fetches = trace.queries_for(_Escalation, 'owner')

    # Assert
    assert first.lead.owner == '1'
    assert first.escalations[0].owner == ['2', '1', '2']
    assert second.lead is None and second.escalations == []
    assert third.lead.owner == 'ready' and third.escalations is None
    assert batches == [{1, 2, 4}]
    assert len(lead_fetches) == 1
    assert list_fetches == lead_fetches
    assert lead_fetches[0].requested == 3


@pytest.mark.anyio
async def test_load_top_down_then_calculate_children_before_parents(app):
    # Arrange
    history = []

    def caption(owner: str) -> str:
        history.append(owner)
        return owner.upper()

    class _Item(BaseModel):
        label: Annotated[str, Derive(caption)]
        owner: Annotated[str, Resolve(_Owners)]

    def summarize(items: list[_Item], owner: str) -> str:
        history.append(owner)
        return ', '.join(item.label for item in items)

    class _Page(BaseModel):
        items: list[_Item]
        summary: Annotated[str, Derive(summarize)]
        owner: Annotated[str, Resolve(_Owners)]

    class _Read(Query[_Page]):
        pass

    @app.queries
    async def owners(q: _Owners) -> dict[int, str]:
        history.append(q.ids)
        return {key: f'name-{key}' for key in q.ids}

    @app.queries(_Read)
    async def read() -> dict:
        return {'owner': 1, 'items': [{'owner': 2}, {'owner': 3}]}

    executor = app.executor_for(_Read)()

    # Act
    result = await executor.fetch(_Read())

    # Assert
    assert result.summary == 'NAME-2, NAME-3'
    assert history == [{1}, {2, 3}, 'name-2', 'name-3', 'name-1']


@pytest.mark.anyio
@pytest.mark.parametrize('kind', ['disabled', 'bounded', 'scoped', 'callable'])
async def test_independent_branches_observe_the_same_batching_limits_as_sibling_fields(app, kind):
    # Arrange
    class _Separate(_Owners):
        batch_fields = False

    class _Bounded(_Owners):
        ids: frozenset[int] = Field(max_length=1)

    class _Scoped(_Owners):
        locale: str = 'en'

    target = {'disabled': _Separate, 'bounded': _Bounded, 'scoped': _Scoped, 'callable': _Owners}[kind]
    batches = []

    async def labels(ids: frozenset[int]) -> dict[int, str]:
        batches.append(ids)
        return {key: str(key) for key in ids}

    @app.queries
    async def owners(q: target) -> dict[int, str]:
        return await labels(q.ids)

    marker = Resolve(resolver=labels) if kind == 'callable' else Resolve(target)

    class _Entry(BaseModel):
        name: Annotated[str, marker]

    class _Two(BaseModel):
        left: _Entry
        right: _Entry

    raw = {'left': {'name': 1}, 'right': {'name': 2}}
    executor = app.executor_for(target)()

    # Act
    (item,) = await render(_Two, [raw], executor)

    # Assert
    assert (item.left.name, item.right.name) == ('1', '2')
    assert batches == [{1}, {2}]


@pytest.mark.anyio
async def test_default_scopes_stay_isolated_even_when_two_branches_have_identical_ids(app):
    # Arrange
    scopes = iter(['first', 'second'])

    class _Scoped(_Owners):
        tenant: str = Field(default_factory=lambda: next(scopes))

    class _Entry(BaseModel):
        name: Annotated[str, Resolve(_Scoped)]

    class _Two(BaseModel):
        left: _Entry
        right: _Entry

    @app.queries
    async def owners(q: _Scoped) -> dict[int, str]:
        return dict.fromkeys(q.ids, q.tenant)

    raw = {'left': {'name': 7}, 'right': {'name': 7}}
    executor = app.executor_for(_Scoped)()

    # Act
    (item,) = await render(_Two, [raw], executor)

    # Assert
    assert (item.left.name, item.right.name) == ('first', 'second')


@pytest.mark.anyio
@pytest.mark.parametrize('failure', [LookupError, asyncio.CancelledError])
async def test_partial_chunk_failure_releases_the_whole_level_batch_for_retry(failure):
    # Arrange
    events = []
    bff = FastBFF(on_event=events.append)
    calls = []

    class _Limited(_Owners):
        max_batch_size = 2

    class _Item(BaseModel):
        name: Annotated[str, Resolve(_Limited)]

    class _List(BaseModel):
        open: list[_Item]
        closed: list[_Item]

    class _Read(Query[_List]):
        pass

    @bff.queries
    async def names(q: _Limited) -> dict[int, str]:
        calls.append(q.ids)
        if len(calls) == 2:
            raise failure
        return {key: str(key) for key in q.ids}

    @bff.queries(_Read)
    async def read() -> dict:
        return {'open': [{'name': 1}, {'name': 2}], 'closed': [{'name': 2}, {'name': 3}]}

    executor = bff.executor_for(_Read)()

    # Act
    with pytest.raises(failure) as error:
        await executor.fetch(_Read())
    result = await executor.fetch(_Read())
    observations = [(e.batch_size, e.error_type) for e in events if isinstance(e, ResolveEvent)]

    # Assert
    assert [item.name for item in result.closed] == ['2', '3']
    assert len(calls) == 4 and max(map(len, calls)) == 2
    assert calls[0] | calls[1] == calls[2] | calls[3] == {1, 2, 3}
    assert observations == [(2, failure), (2, failure), (2, None), (2, None)]
    if failure is LookupError:
        assert 'While resolving _List.open.' in error.value.__notes__
        assert 'While resolving _List.closed.' in error.value.__notes__


@pytest.mark.anyio
@pytest.mark.parametrize(
    ('raw', 'error', 'message'),
    [
        ({'open': 1, 'closed': []}, ResolveError, 'nested rows'),
        ({'open': [{'owner_id': 'invalid'}], 'closed': []}, ValidationError, 'integer'),
    ],
)
async def test_bad_nested_inputs_report_the_affected_branch(app, raw, error, message):
    # Arrange
    @app.queries
    async def owners(q: _Owners) -> dict[int, str]:
        raise AssertionError('Invalid keys should fail before dispatch')

    executor = app.executor_for(_Owners)()

    # Act
    with pytest.raises(error) as caught:
        await render(_Board, [raw], executor)

    # Assert
    caught.match(message)
    assert 'While resolving _Board.open.' in caught.value.__notes__
    assert 'While resolving _Board.closed.' not in caught.value.__notes__


@pytest.mark.anyio
async def test_failure_at_one_depth_cancels_other_batches_before_starting_grandchildren():
    # Arrange
    bff = FastBFF(parallel=True)
    started = asyncio.Event()
    cleaned_up = asyncio.Event()
    children = []

    async def fail(ids: frozenset[int]) -> dict[int, str]:
        await started.wait()
        raise LookupError('failed sibling')

    async def pending(ids: frozenset[int]) -> dict[int, str]:
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaned_up.set()

    class _Left(BaseModel):
        name: Annotated[str, Resolve(resolver=fail)]
        ticket: _Ticket

    class _Right(BaseModel):
        name: Annotated[str, Resolve(resolver=pending)]

    class _Root(BaseModel):
        left: _Left
        right: _Right

    class _Read(Query[_Root]):
        pass

    @bff.queries
    async def owners(q: _Owners) -> dict[int, str]:
        children.append(q.ids)
        return {key: str(key) for key in q.ids}

    @bff.queries(_Read)
    async def read() -> dict:
        return {'left': {'name': 1, 'ticket': {'owner_id': 3}}, 'right': {'name': 2}}

    executor = bff.executor_for(_Read)()

    # Act
    async with asyncio.timeout(3):
        with pytest.raises(LookupError) as error:
            await executor.fetch(_Read())

    # Assert
    error.match('failed sibling')
    assert 'While resolving _Root.left.' in error.value.__notes__
    assert cleaned_up.is_set()
    assert children == []
