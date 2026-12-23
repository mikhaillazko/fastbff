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


def check_membership(item: Membership) -> None:
    assert_type(item.members, list[Person])
    assert_type(item.count, int)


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
assert_type(app.explain(Teams), QueryPlan)


async def check_fetch(ex: QueryExecutor, mock: QueryExecutorMock) -> None:
    query = People(ids=frozenset({3}))
    assert_type(await people(query), dict[int, Person])
    assert_type(teams(), list[TeamRow])
    assert_type(await ex.fetch(query), dict[int, Person])
    assert_type(await ex.fetch(Members(ids=frozenset({1}))), dict[int, list[Person]])
    assert_type(await ex.fetch(Teams()), list[Team])
    assert_type(await mock.fetch(Teams()), list[Team])
    assert_type(QueryExecutorMock.create(app.query_annotations, strict=True), QueryExecutorMock)
    assert_type(app.executor_for(Teams)(), QueryExecutor)
    detail = app.project(Teams, into=Summary)
    assert_type(detail, Projection[Teams, list[Summary]])
    mock.stub_projection(detail, [Summary(owner=1)])
    mock.stub_projection(app.project(First, into=Team), None)
    assert_type(await detail.fetch(ex, Teams()), list[Summary])
    assert_type(await app.project(Rows, into=Summary).fetch(ex, Rows()), list[Summary])
    assert_type(await app.project(First, into=Team).fetch(ex, First()), Team | None)
    assert_type(await app.project(Single, into=Team).fetch(ex, Single()), Team)
    assert_type(await app.project(MaybeRows, into=Team).fetch(ex, MaybeRows()), list[Team] | None)
    assert_type(app.project(Rows, into=Team, via=(People,)), Projection[Rows, list[Team]])
    with profile() as trace:
        assert_type(trace, ExecutionProfile)
        assert_type(trace.spans, tuple[ProfileSpan, ...])
        assert_type(trace.queries_for(Team, 'owner'), tuple[QueryEvent, ...])
        assert_type(trace.calls_for(People), int)


def check_sync_fetch(sync: SyncQueryExecutor) -> None:
    assert_type(sync.fetch(Teams()), list[Team])
    assert_type(app.project(Rows, into=Team).fetch_sync(sync, Rows()), list[Team])


def check_projections(
    converter: SqlalchemyConverter, statement: Select[Any], table: Table, selection: SourceSelection
) -> None:
    assert_type(selection.columns, tuple[str, ...] | None)
    assert_type(selection.derived, frozenset[str])
    page = select_page(table, selection, columns=('id', 'owner'), filters={'owner': 3}, order_by=('-id',), limit=10)
    assert_type(page, Select)
    assert_type(converter.execute_all(page, row_type=TeamRow), list[TeamRow])
    assert_type(converter.execute_all(statement), list[dict[str, Any]])
    assert_type(converter.execute_one(statement), dict[str, Any] | None)
    assert_type(converter.execute_all(statement, row_type=TeamRow), list[TeamRow])
    assert_type(converter.execute_one(statement, row_type=TeamRow), TeamRow | None)
    two_columns = select(literal(1).label('id'), literal(2).label('owner'))
    assert_type(converter.execute_all(two_columns), list[dict[str, Any]])
    assert_type(converter.execute_one(two_columns, row_type=TeamRow), TeamRow | None)
