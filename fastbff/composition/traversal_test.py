"""Combine compatible relations at one depth while keeping each branch's shape."""

from typing import Annotated

import pytest
from pydantic import BaseModel
from pydantic import Field

from fastbff import Derive
from fastbff import EntityQuery
from fastbff import FastBFF
from fastbff import Query
from fastbff import Resolve
from fastbff import profile


class _Owners(EntityQuery[int, str]):
    ids: frozenset[int]


class _Ticket(BaseModel, extra='forbid'):
    owner: Annotated[str, Resolve(_Owners, source='owner_id')]


class _Board(BaseModel):
    open: list[_Ticket]
    closed: list[_Ticket]


class _ReadBoard(Query[_Board]):
    pass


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
