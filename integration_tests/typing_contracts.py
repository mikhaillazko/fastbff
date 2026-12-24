"""Static regression checks for application code. Checked by ty, outside the package."""

from typing import Annotated
from typing import Any
from typing import TypedDict
from typing import assert_type

from pydantic import BaseModel
from sqlalchemy import Select
from sqlalchemy import Table
from sqlalchemy import literal
from sqlalchemy import select

from fastbff import Ancestor
from fastbff import Collect
from fastbff import Derive
from fastbff import EntityQuery
from fastbff import ExecutionProfile
from fastbff import FastBFF
from fastbff import ProfileSpan
from fastbff import Projection
from fastbff import Query
from fastbff import QueryEvent
from fastbff import QueryExecutor
from fastbff import QueryExecutorMock
from fastbff import QueryPlan
from fastbff import QueryRouter
from fastbff import Resolve
from fastbff import SourceSelection
from fastbff import SyncQueryExecutor
from fastbff import profile
from fastbff.sqlalchemy import SqlalchemyConverter
from fastbff.sqlalchemy import select_page


class Person(BaseModel):
    id: int


class People(EntityQuery[int, Person]):
    ids: frozenset[int]


class Members(EntityQuery[int, list[Person]]):
    ids: frozenset[int]


def count_members(members: list[Person]) -> int:
    return len(members)


class Membership(BaseModel):
    id: int
    members: Annotated[list[Person], Resolve(Members, source='id')]
    count: Annotated[int, Derive(count_members)]


async def check_membership(ex: QueryExecutor, item: Membership) -> None:
    # Arrange
    query = Members(ids=frozenset({1}))

    # Act
    groups = await ex.fetch(query)
    members = item.members
    count = item.count

    # Assert
    assert_type(groups, dict[int, list[Person]])
    assert_type(members, list[Person])
    assert_type(count, int)


class Ticket(BaseModel):
    board: Annotated[str, Ancestor('name')]
    owner: Annotated[Person, Resolve(People, source='owner_id')]


class Board(BaseModel):
    name: str
    tickets: list[Ticket]
    owner_ids: Annotated[list[int], Collect('tickets.owner.id')]


class ReadBoard(Query[Board]):
    pass


async def check_nested_board(ex: QueryExecutor) -> None:
    # Arrange
    query = ReadBoard()

    # Act
    result = await ex.fetch(query)
    board_name = result.tickets[0].board
    owner_ids = result.owner_ids

    # Assert
    assert_type(result, Board)
    assert_type(board_name, str)
    assert_type(owner_ids, list[int])


class Team(BaseModel):
    owner: Annotated[Person | None, Resolve(People)]


class TeamRow(TypedDict):
    owner: int


class Teams(Query[list[Team]]):
    pass


class Rows(Query[list[TeamRow]]):
    pass


class First(Query[TeamRow | None]):
    pass


class Single(Query[TeamRow]):
    pass


class MaybeRows(Query[list[TeamRow] | None]):
    pass


class Summary(BaseModel):
    owner: int


router = QueryRouter()


@router.queries
async def people(q: People) -> dict[int, Person]:
    return {i: Person(id=i) for i in q.ids}


@router.queries(Teams)
def teams() -> list[TeamRow]:
    return [{'owner': 3}]


app = FastBFF()
app.include_router(router)


def check_plan() -> None:
    # Arrange
    root = Teams

    # Act
    plan = app.explain(root)

    # Assert
    assert_type(plan, QueryPlan)


async def check_decorated_handlers() -> None:
    # Arrange
    query = People(ids=frozenset({3}))

    # Act
    people_by_id = await people(query)
    rows = teams()

    # Assert
    assert_type(people_by_id, dict[int, Person])
    assert_type(rows, list[TeamRow])


def check_executor_factories() -> None:
    # Arrange
    annotations = app.query_annotations

    # Act
    mock = QueryExecutorMock.create(annotations, strict=True)
    executor = app.executor_for(Teams)()

    # Assert
    assert_type(mock, QueryExecutorMock)
    assert_type(executor, QueryExecutor)


async def check_fetch(ex: QueryExecutor, mock: QueryExecutorMock) -> None:
    # Arrange
    query = People(ids=frozenset({3}))

    # Act
    people_by_id = await ex.fetch(query)
    rendered = await ex.fetch(Teams())
    stubbed = await mock.fetch(Teams())

    # Assert
    assert_type(people_by_id, dict[int, Person])
    assert_type(rendered, list[Team])
    assert_type(stubbed, list[Team])


async def check_projected_fetch(ex: QueryExecutor, mock: QueryExecutorMock) -> None:
    # Arrange
    detail = app.project(Teams, into=Summary)
    first = app.project(First, into=Team)
    mock.stub_projection(detail, [Summary(owner=1)])
    mock.stub_projection(first, None)

    # Act
    details = await detail.fetch(ex, Teams())
    summaries = await app.project(Rows, into=Summary).fetch(ex, Rows())
    optional_team = await first.fetch(ex, First())
    team = await app.project(Single, into=Team).fetch(ex, Single())
    optional_teams = await app.project(MaybeRows, into=Team).fetch(ex, MaybeRows())
    discovered = app.project(Rows, into=Team, via=(People,))

    # Assert
    assert_type(detail, Projection[Teams, list[Summary]])
    assert_type(details, list[Summary])
    assert_type(summaries, list[Summary])
    assert_type(optional_team, Team | None)
    assert_type(team, Team)
    assert_type(optional_teams, list[Team] | None)
    assert_type(discovered, Projection[Rows, list[Team]])


def check_profile() -> None:
    # Arrange
    scope = profile()

    # Act
    with scope as trace:
        spans = trace.spans
        owner_queries = trace.queries_for(Team, 'owner')
        calls = trace.calls_for(People)

    # Assert
    assert_type(trace, ExecutionProfile)
    assert_type(spans, tuple[ProfileSpan, ...])
    assert_type(owner_queries, tuple[QueryEvent, ...])
    assert_type(calls, int)


def check_sync_fetch(sync: SyncQueryExecutor) -> None:
    # Arrange
    view = app.project(Rows, into=Team)

    # Act
    rendered = sync.fetch(Teams())
    projected = view.fetch_sync(sync, Rows())

    # Assert
    assert_type(rendered, list[Team])
    assert_type(projected, list[Team])


def check_source_selection(converter: SqlalchemyConverter, table: Table, selection: SourceSelection) -> None:
    # Arrange
    columns_to_select = ('id', 'owner')
    filters = {'owner': 3}

    # Act
    columns = selection.columns
    derived = selection.derived
    page = select_page(table, selection, columns=columns_to_select, filters=filters, order_by=('-id',), limit=10)
    rows = converter.execute_all(page, row_type=TeamRow)

    # Assert
    assert_type(columns, tuple[str, ...] | None)
    assert_type(derived, frozenset[str])
    assert_type(page, Select)
    assert_type(rows, list[TeamRow])


def check_projections(converter: SqlalchemyConverter, statement: Select[Any]) -> None:
    # Arrange
    row_type = TeamRow

    # Act
    raw_rows = converter.execute_all(statement)
    raw_row = converter.execute_one(statement)
    typed_rows = converter.execute_all(statement, row_type=row_type)
    typed_row = converter.execute_one(statement, row_type=row_type)

    # Assert
    assert_type(raw_rows, list[dict[str, Any]])
    assert_type(raw_row, dict[str, Any] | None)
    assert_type(typed_rows, list[TeamRow])
    assert_type(typed_row, TeamRow | None)


def check_multi_column_projection(converter: SqlalchemyConverter) -> None:
    # Arrange
    two_columns = select(literal(1).label('id'), literal(2).label('owner'))

    # Act
    rows = converter.execute_all(two_columns)
    row = converter.execute_one(two_columns, row_type=TeamRow)

    # Assert
    assert_type(rows, list[dict[str, Any]])
    assert_type(row, TeamRow | None)
