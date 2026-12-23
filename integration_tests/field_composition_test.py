"""Cross-boundary reads use one authorized page and expose only public fields."""

from typing import Annotated
from typing import TypedDict

import pytest
from fastapi import Depends
from fastapi import FastAPI
from fastapi import Header
from fastapi.testclient import TestClient
from pydantic import BaseModel
from pydantic import Field
from sqlalchemy import Column
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from fastbff import Derive
from fastbff import EntityQuery
from fastbff import FastBFF
from fastbff import Query
from fastbff import QueryRouter
from fastbff import Resolve
from fastbff import SourceSelection
from fastbff import SourceSelectionError
from fastbff import SyncQueryExecutor
from fastbff.sqlalchemy import SqlalchemyConverter
from fastbff.sqlalchemy import select_page


class _Row(TypedDict, total=False):
    id: int
    capacity: int


class _Teams(Query[list[_Row]]):
    pass


class _Members(EntityQuery[int, list[str]]):
    ids: frozenset[int]


class _Pending(EntityQuery[int, int]):
    ids: frozenset[int]


def _free_seats(capacity: int, pending: int, members: list[str]) -> int:
    return capacity - pending - len(members)


def _can_invite(available: int) -> bool:
    return available > 0


class _Team(BaseModel, extra='forbid'):
    id: int
    invites_allowed: Annotated[bool, Derive(_can_invite)]
    available: Annotated[int, Derive(_free_seats)] = Field(exclude=True)
    members: Annotated[list[str], Resolve(_Members, source='id')]
    pending: Annotated[int, Resolve(_Pending, source='id')]


@pytest.fixture()
def database(request):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    request.addfinalizer(engine.dispose)
    teams = Table(
        'teams',
        MetaData(),
        Column('id', Integer, primary_key=True),
        Column('tenant', Integer),
        Column('capacity', Integer),
        Column('invites_allowed', Integer),
    )
    teams.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            teams.insert(),
            [
                {'id': 1, 'tenant': 7, 'capacity': 3},
                {'id': 2, 'tenant': 8, 'capacity': 1},
                {'id': 3, 'tenant': 7, 'capacity': 2},
            ],
        )
    return engine, teams


@pytest.mark.parametrize('parallel', [False, True])
def test_one_scoped_page_drives_two_batch_loaders_and_local_calculations(database, parallel):
    # Arrange
    engine, teams = database
    bff = FastBFF(parallel=parallel)
    directory = QueryRouter()
    invitations = QueryRouter()
    batches = {}
    statements = []

    @directory.queries
    async def members(q: _Members) -> dict[int, list[str]]:
        batches.setdefault('members', []).append(q.ids)
        return {key: ['Ana', 'Lee'] for key in q.ids if key == 1}

    @invitations.queries
    async def pending(q: _Pending) -> dict[int, int]:
        batches.setdefault('pending', []).append(q.ids)
        return dict.fromkeys(q.ids, 1)

    def tenant(x_tenant: Annotated[int, Header()]):
        return x_tenant

    @bff.queries(_Teams)
    def read(selection: SourceSelection, scope: Annotated[int, Depends(tenant)]) -> list[_Row]:
        statement = select_page(teams, selection, columns=('id', 'capacity'), order_by=('id',)).where(
            teams.c.tenant == scope
        )
        statements.append(tuple(statement.selected_columns.keys()))
        with Session(engine) as session:
            return SqlalchemyConverter(session).execute_all(statement, row_type=_Row)

    bff.include_router(directory)
    bff.include_router(invitations)
    detail = bff.project(_Teams, into=_Team)
    api = FastAPI()

    @api.get('/teams')
    def team_page(ex: Annotated[SyncQueryExecutor, Depends(detail.sync_provider)]) -> list[_Team]:
        return detail.fetch_sync(ex, _Teams())

    # Act
    with TestClient(api) as client:
        response = client.get('/teams', headers={'X-Tenant': '7'})
    params = api.openapi()['paths']['/teams']['get']['parameters']

    # Assert
    assert response.status_code == 200
    assert response.json() == [
        {'id': 1, 'invites_allowed': False, 'members': ['Ana', 'Lee'], 'pending': 1},
        {'id': 3, 'invites_allowed': True, 'members': [], 'pending': 1},
    ]
    assert statements == [('id', 'capacity')]
    assert batches == {'members': [{1, 3}], 'pending': [{1, 3}]}
    assert [p['name'] for p in params] == ['x-tenant']


@pytest.mark.anyio
async def test_sql_cannot_order_by_a_calculation_that_shadows_a_real_column(app, database):
    # Arrange
    _, teams = database

    class _View(BaseModel):
        invites_allowed: Annotated[bool, Derive(lambda capacity: capacity > 0)]

    @app.queries(_Teams)
    async def read(selection: SourceSelection) -> list[_Row]:
        select_page(teams, selection, columns=('capacity', 'invites_allowed'), order_by=('invites_allowed',))
        raise AssertionError('The calculated field cannot be used for SQL ordering')

    detail = app.project(_Teams, into=_View)

    # Act
    with pytest.raises(SourceSelectionError) as exc_info:
        await detail.fetch(detail.provider(), _Teams())

    # Assert
    exc_info.match('local source column')
