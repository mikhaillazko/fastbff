"""Verify the executed SQL, the resulting DTOs and the actual loader work together."""

import runpy
from dataclasses import FrozenInstanceError
from dataclasses import dataclass
from dataclasses import field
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
from fastbff import ExecutionProfile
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


@dataclass
class _SourceCalls:
    statements: list[str] = field(default_factory=list)
    selections: list[SourceSelection] = field(default_factory=list)
    batches: list[frozenset[UserId]] = field(default_factory=list)
    first_pages: list[list[Summary]] = field(default_factory=list)
    profiles: list[ExecutionProfile] = field(default_factory=list)


@pytest.fixture()
def source_calls() -> _SourceCalls:
    return _SourceCalls()


@pytest.fixture()
def team_views(app, request, source_calls):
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

    @event.listens_for(engine, 'before_cursor_execute')
    def record(conn, cursor, statement, params, ctx, many):
        source_calls.statements.append(statement)

    def current_tenant(x_tenant: Annotated[int, Header()]):
        return x_tenant

    @app.queries
    def read(q: ReadTeams, selection: SourceSelection, tenant: Annotated[int, Depends(current_tenant)]) -> list[Row]:
        source_calls.selections.append(selection)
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
        source_calls.batches.append(q.ids)
        return {key: f'user-{key}' for key in q.ids}

    summary = app.project(ReadTeams, into=Summary)
    detail = app.project(ReadTeams, into=Detail, via=(Directory,))
    return summary, detail


def test_summary_plan_distinguishes_source_selection_from_dependencies(team_views):
    # Arrange
    summary, _ = team_views

    # Act
    plan = summary.explain()

    # Assert
    (root,) = plan.queries
    assert root.selection_parameter == 'selection'
    assert root.handler.dependencies == ('tenant',)
    assert not root.handler.uses_executor
    assert 'SourceSelection' in str(plan)


@pytest.fixture()
def team_api(app, team_views, source_calls):
    summary, detail = team_views
    api = FastAPI()

    @api.get('/summary')
    async def summaries(ex: Annotated[QueryExecutor, Depends(summary.provider)]):
        with profile() as trace:
            first = await summary.fetch(ex, ReadTeams())
            cached = await summary.fetch(ex, ReadTeams())
            second = await summary.fetch(ex, ReadTeams(offset=2))
        source_calls.first_pages.extend([first, cached])
        source_calls.profiles.append(trace)
        return first + second

    @api.get('/detail')
    async def details(ex: Annotated[QueryExecutor, Depends(detail.provider)]):
        return await detail.fetch(ex, ReadTeams(offset=1))

    @api.get('/raw')
    async def raw(ex: Annotated[QueryExecutor, Depends(app.executor_for(ReadTeams))]):
        return await ex.fetch(ReadTeams())

    return api


def test_team_routes_only_expose_the_tenant_header(team_api):
    # Arrange
    expected_paths = {'/summary', '/detail', '/raw'}

    # Act
    paths = team_api.openapi()['paths']

    # Assert
    assert set(paths) == expected_paths
    for path in paths.values():
        assert [p['name'] for p in path['get']['parameters']] == ['x-tenant']


def test_missing_tenant_rejects_the_request_before_sql(team_api, source_calls):
    # Arrange
    path = '/summary'

    # Act
    with TestClient(team_api) as client:
        response = client.get(path)

    # Assert
    assert response.status_code == 422
    assert source_calls.statements == []


def test_summary_reuses_the_first_page_without_loading_relations(team_api, source_calls):
    # Arrange
    headers = {'X-Tenant': '1'}

    # Act
    with TestClient(team_api) as client:
        response = client.get('/summary', headers=headers)

    # Assert
    assert response.status_code == 200
    assert response.json() == [{'id': i} for i in [2, 3, 4, 1]]
    first, cached = source_calls.first_pages
    assert first == cached
    (trace,) = source_calls.profiles
    assert trace.calls_for(Directory) == 0
    assert trace.calls_for(ReadTeams) == 2
    assert source_calls.batches == []
    assert len(source_calls.statements) == 2
    assert all('owner_id' not in sql and 'reviewer_id' not in sql for sql in source_calls.statements)


def test_detail_loads_relations_only_for_the_authorized_page(team_api, source_calls):
    # Arrange
    headers = {'X-Tenant': '1'}

    # Act
    with TestClient(team_api) as client:
        response = client.get('/detail', headers=headers)

    # Assert
    assert response.status_code == 200
    assert response.json() == [
        {'id': 3, 'owner': 'user-3', 'reviewer': 'user-4'},
        {'id': 4, 'owner': 'user-4', 'reviewer': 'user-5'},
    ]
    assert source_calls.batches == [{3, 4, 5}]
    (sql,) = source_calls.statements
    assert 'owner_id' in sql
    assert 'reviewer_id' in sql
    assert 'score' not in sql.split('FROM')[0]


def test_source_selection_and_tenant_filters_stay_local_to_each_request(team_api, source_calls):
    # Arrange
    first_tenant = {'X-Tenant': '1'}
    second_tenant = {'X-Tenant': '2'}

    # Act
    with TestClient(team_api) as client:
        summary = client.get('/summary', headers=first_tenant)
        detail = client.get('/detail', headers=first_tenant)
        raw = client.get('/raw', headers=second_tenant)

    # Assert
    assert summary.status_code == detail.status_code == raw.status_code == 200
    assert raw.json() == [{'id': 6, 'owner_id': 6, 'reviewer_id': 7, 'region': 'east', 'score': 90}]
    assert source_calls.batches == [{3, 4, 5}]
    assert source_calls.selections == [
        SourceSelection(('id',)),
        SourceSelection(('id',)),
        SourceSelection(('id', 'owner_id', 'reviewer_id'), frozenset({'owner', 'reviewer'})),
        SourceSelection(),
    ]
    assert len(source_calls.statements) == 4
    for sql in source_calls.statements:
        assert 'secret' not in sql and 'east' not in sql
        assert 'WHERE teams.region =' in sql and 'teams.tenant =' in sql
        assert 'ORDER BY teams.score DESC, teams.id ASC' in sql and 'LIMIT' in sql and 'OFFSET' in sql


@pytest.fixture()
def parameterless_inputs(app):
    inputs = []

    @app.queries(ReadTeams)
    async def source(*, selection: SourceSelection) -> list[Row]:
        inputs.append(selection)
        return [{'id': 42}]

    return inputs


@pytest.mark.anyio
async def test_source_selection_works_without_a_query_parameter_or_fastapi(app, parameterless_inputs):
    # Arrange
    standalone = QueryExecutor.create(app.query_annotations)
    view = app.project(ReadTeams, into=Summary)
    executor = view.provider()

    # Act
    raw = await standalone.fetch(ReadTeams())
    projected = await view.fetch(executor, ReadTeams())

    # Assert
    assert raw == [{'id': 42}]
    assert projected == [Summary(id=42)]
    assert parameterless_inputs == [SourceSelection(), SourceSelection(('id',))]


@pytest.mark.anyio
async def test_injected_source_selection_is_frozen(app, parameterless_inputs):
    # Arrange
    view = app.project(ReadTeams, into=Summary)
    await view.fetch(view.provider(), ReadTeams())
    (selection,) = parameterless_inputs

    # Act
    with pytest.raises(FrozenInstanceError):
        selection.columns = ('extra',)

    # Assert
    assert selection.columns == ('id',)


class _Ranked(Summary):
    label: str = 'team'

    @computed_field
    @property
    def score(self) -> int:
        return -self.id


@pytest.fixture()
def ranked_inputs(app):
    inputs = []

    @app.queries(ReadTeams)
    async def source(selection: SourceSelection) -> list[Row]:
        inputs.append(selection)
        return [{'id': 42}]

    return inputs


@pytest.mark.anyio
async def test_model_defaults_and_computed_fields_are_local(app, ranked_inputs):
    # Arrange
    view = app.project(ReadTeams, into=_Ranked)
    executor = view.provider()

    # Act
    (result,) = await view.fetch(executor, ReadTeams())

    # Assert
    assert ranked_inputs == [SourceSelection(('id',), frozenset({'score'}))]
    assert result.model_dump() == {'id': 42, 'label': 'team', 'score': -42}


@pytest.mark.anyio
async def test_computed_field_cannot_order_a_matching_table_column(app, ranked_inputs):
    # Arrange
    teams = Table('teams', MetaData(), Column('id', Integer), Column('score', Integer))
    view = app.project(ReadTeams, into=_Ranked)
    await view.fetch(view.provider(), ReadTeams())
    (selection,) = ranked_inputs

    # Act
    with pytest.raises(SourceSelectionError) as exc_info:
        select_page(teams, selection, columns=('id', 'score'), order_by=('score',), limit=1)

    # Assert
    exc_info.match('local source column')


def test_duplicate_selection_inputs_are_rejected(app):
    # Arrange
    def duplicate(a: SourceSelection, b: SourceSelection) -> list[Row]:
        return []

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.queries(ReadTeams)(duplicate)

    # Assert
    exc_info.match('multiple SourceSelection')


def test_selection_cannot_also_be_a_dependency(app):
    # Arrange
    @app.queries(ReadTeams)
    def conflict(value: Annotated[SourceSelection, Depends(SourceSelection)]) -> list[Row]:
        return []

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.project(ReadTeams, into=Summary)

    # Assert
    exc_info.match('both a SourceSelection and a dependency')


@pytest.mark.anyio
async def test_readme_page_example_runs_against_sqlite(tmp_path, request):
    # Arrange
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
    executor = view.provider()

    # Act
    page = await view.fetch(executor, query)

    # Assert
    assert [row.id for row in page] == list(range(1, 21))
