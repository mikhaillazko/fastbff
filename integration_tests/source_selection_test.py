"""Verify the executed SQL, the resulting DTOs and the actual loader work together."""

import asyncio
import runpy
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Annotated
from typing import NewType
from typing import TypedDict

import pytest
from fastapi import Depends
from fastapi import FastAPI
from fastapi import Header
from fastapi.testclient import TestClient
from pydantic import BaseModel
from pydantic import Field
from pydantic import computed_field
from sqlalchemy import Column
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy.orm import Session
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from fastbff import EntityQuery
from fastbff import Query
from fastbff import QueryExecutor
from fastbff import QueryRegistrationError
from fastbff import SourceSelection
from fastbff import SourceSelectionError
from fastbff import profile
from fastbff.sqlalchemy import SqlalchemyConverter
from fastbff.sqlalchemy import select_page

UserId = NewType('UserId', int)


class Row(TypedDict, total=False):
    id: int
    owner_id: UserId
    reviewer_id: UserId
    region: str
    score: int


class ReadTeams(Query[list[Row]]):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=2, ge=0)
    region: str = 'east'


class Directory(EntityQuery[UserId, str]):
    ids: frozenset[UserId]


class Summary(BaseModel):
    id: int


class Detail(Summary):
    owner: str = Field(validation_alias='owner_id')
    reviewer: str = Field(validation_alias='reviewer_id')


def test_source_applies_authorization_and_page_operations_before_loading_relations(app, request):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    request.addfinalizer(engine.dispose)
    teams = Table(
        'teams',
        MetaData(),
        Column('id', Integer, primary_key=True),
        Column('tenant', Integer),
        Column('owner_id', Integer),
        Column('reviewer_id', Integer),
        Column('region', String),
        Column('score', Integer),
        Column('secret', String),
    )
    teams.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            teams.insert(),
            [
                dict(id=i, tenant=tenant, region=region, score=score, owner_id=i, reviewer_id=i + 1, secret='hidden')
                for i, tenant, region, score in [
                    (1, 1, 'east', 10),
                    (2, 1, 'east', 40),
                    (3, 1, 'east', 20),
                    (4, 1, 'east', 20),
                    (5, 1, 'west', 80),
                    (6, 2, 'east', 90),
                ]
            ],
        )

    statements, inputs, batches = [], [], []

    @event.listens_for(engine, 'before_cursor_execute')
    def record(conn, cursor, statement, params, ctx, many):
        statements.append(statement)

    def current_tenant(x_tenant: Annotated[int, Header()]):
        return x_tenant

    @app.queries
    def read(q: ReadTeams, selection: SourceSelection, tenant: Annotated[int, Depends(current_tenant)]) -> list[Row]:
        inputs.append(selection)
        statement = select_page(
            teams,
            selection,
            columns=('id', 'owner_id', 'reviewer_id', 'region', 'score'),
            filters={'region': q.region},
            order_by=('-score', 'id'),
            offset=q.offset,
            limit=q.limit,
        ).where(teams.c.tenant == tenant)
        with Session(engine) as session:
            return SqlalchemyConverter(session).execute_all(statement, row_type=Row)

    @app.queries
    async def users(q: Directory) -> dict[UserId, str]:
        batches.append(q.ids)
        return {key: f'user-{key}' for key in q.ids}

    summary = app.project(ReadTeams, into=Summary)
    detail = app.project(ReadTeams, into=Detail, via=(Directory,))
    (root,) = summary.explain().queries
    assert root.selection_parameter == 'selection' and root.handler.dependencies == ('tenant',)
    assert not root.handler.uses_executor and 'SourceSelection' in str(summary.explain())
    api = FastAPI()

    @api.get('/summary')
    async def summaries(ex: Annotated[QueryExecutor, Depends(summary.provider)]):
        with profile() as trace:
            first = await summary.fetch(ex, ReadTeams())
            assert first == await summary.fetch(ex, ReadTeams())
            second = await summary.fetch(ex, ReadTeams(offset=2))
        assert trace.calls_for(Directory) == 0 and trace.calls_for(ReadTeams) == 2
        return first + second

    @api.get('/detail')
    async def details(ex: Annotated[QueryExecutor, Depends(detail.provider)]):
        return await detail.fetch(ex, ReadTeams(offset=1))

    @api.get('/raw')
    async def raw(ex: Annotated[QueryExecutor, Depends(app.executor_for(ReadTeams))]):
        return await ex.fetch(ReadTeams())

    for path in api.openapi()['paths'].values():
        assert [p['name'] for p in path['get']['parameters']] == ['x-tenant']
    with TestClient(api) as client:
        assert client.get('/summary').status_code == 422
        assert not statements
        assert client.get('/summary', headers={'X-Tenant': '1'}).json() == [{'id': i} for i in [2, 3, 4, 1]]
        assert not batches
        assert client.get('/detail', headers={'X-Tenant': '1'}).json() == [
            {'id': 3, 'owner': 'user-3', 'reviewer': 'user-4'},
            {'id': 4, 'owner': 'user-4', 'reviewer': 'user-5'},
        ]
        assert client.get('/raw', headers={'X-Tenant': '2'}).json() == [
            {'id': 6, 'owner_id': 6, 'reviewer_id': 7, 'region': 'east', 'score': 90}
        ]
    assert batches == [{3, 4, 5}]
    assert inputs == [
        SourceSelection(('id',)),
        SourceSelection(('id',)),
        SourceSelection(('id', 'owner_id', 'reviewer_id'), frozenset({'owner', 'reviewer'})),
        SourceSelection(),
    ]
    assert len(statements) == 4
    for sql in statements:
        assert 'secret' not in sql and 'east' not in sql
        assert 'WHERE teams.region =' in sql and 'teams.tenant =' in sql
        assert 'ORDER BY teams.score DESC, teams.id ASC' in sql and 'LIMIT' in sql and 'OFFSET' in sql
    assert all('owner_id' not in sql and 'reviewer_id' not in sql for sql in statements[:2])
    assert 'owner_id' in statements[2] and 'reviewer_id' in statements[2]
    assert 'score' not in statements[2].split('FROM')[0]


def test_source_selection_works_without_a_query_parameter_or_fastapi(app):
    inputs = []

    @app.queries(ReadTeams)
    async def source(*, selection: SourceSelection) -> list[Row]:
        inputs.append(selection)
        return [{'id': 42}]

    async def run():
        assert await QueryExecutor.create(app.query_annotations).fetch(ReadTeams()) == [{'id': 42}]
        view = app.project(ReadTeams, into=Summary)
        assert await view.fetch(view.provider(), ReadTeams()) == [Summary(id=42)]

    asyncio.run(run())
    assert inputs == [SourceSelection(), SourceSelection(('id',))]
    with pytest.raises(FrozenInstanceError):
        inputs[1].columns = ('extra',)


def test_model_defaults_and_computed_fields_are_local_even_when_the_table_has_a_matching_name(app):
    class Ranked(Summary):
        label: str = 'team'

        @computed_field
        @property
        def score(self) -> int:
            return -self.id

    teams = Table('teams', MetaData(), Column('id', Integer), Column('score', Integer))

    @app.queries(ReadTeams)
    async def source(selection: SourceSelection) -> list[Row]:
        assert selection == SourceSelection(('id',), frozenset({'score'}))
        with pytest.raises(SourceSelectionError, match='local source column'):
            select_page(teams, selection, columns=('id', 'score'), order_by=('score',), limit=1)
        return [{'id': 42}]

    view = app.project(ReadTeams, into=Ranked)
    (result,) = asyncio.run(view.fetch(view.provider(), ReadTeams()))
    assert result.model_dump() == {'id': 42, 'label': 'team', 'score': -42}


def test_duplicate_or_conflicting_selection_inputs_are_rejected(app):
    with pytest.raises(QueryRegistrationError, match='multiple SourceSelection'):

        @app.queries(ReadTeams)
        def duplicate(a: SourceSelection, b: SourceSelection) -> list[Row]:
            return []

    @app.queries(ReadTeams)
    def conflict(value: Annotated[SourceSelection, Depends(SourceSelection)]) -> list[Row]:
        return []

    with pytest.raises(QueryRegistrationError, match='both a SourceSelection and a dependency'):
        app.project(ReadTeams, into=Summary)


def test_readme_page_example_runs_against_sqlite(tmp_path, request):
    readme = (Path(__file__).parents[1] / 'README.md').read_text()
    sections = (
        '## Quickstart',
        '## Project one handler into different responses',
        '### Select columns and paginate at the source',
    )
    code = [readme.split(title + '\n', 1)[1].split('```python\n', 1)[1].split('\n```', 1)[0] for title in sections]
    example = tmp_path / 'pages.py'
    example.write_text('\n\n'.join(code))
    module = runpy.run_path(str(example))
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    request.addfinalizer(engine.dispose)
    teams = Table('teams', MetaData(), Column('id', Integer), Column('owner_id', Integer), Column('region', String))
    teams.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(teams.insert(), [{'id': i, 'owner_id': 10, 'region': 'west'} for i in range(24)])
    view = module['team_pages'](teams, sessionmaker(engine))
    query = module['BrowseTeams'](region='west', offset=1)
    page = asyncio.run(view.fetch(view.provider(), query))
    assert [row.id for row in page] == list(range(1, 21))
