# fastbff

[![CI](https://github.com/mikhaillazko/fastbff/actions/workflows/ci.yml/badge.svg)](https://github.com/mikhaillazko/fastbff/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/mikhaillazko/fastbff/graph/badge.svg)](https://codecov.io/gh/mikhaillazko/fastbff)
[![PyPI](https://img.shields.io/pypi/v/fastbff.svg)](https://pypi.org/project/fastbff/)
[![Python versions](https://img.shields.io/pypi/pyversions/fastbff.svg)](https://pypi.org/project/fastbff/)
[![License: MIT](https://img.shields.io/pypi/l/fastbff.svg)](https://github.com/mikhaillazko/fastbff/blob/master/LICENSE)

**fastbff** builds Pydantic responses from batched queries in FastAPI.
If 100 teams share 12 owners, a team query can return the owner IDs and
a single user query can load all 12 owners. The endpoint receives
validated team models.

> This guide describes the development branch. See the [changelog](CHANGELOG.md)
> for release changes and [the work log](TODO.md) for architectural decisions.
> The [0.2 to 0.3 migration guide](docs/migration/0.2-to-0.3.md) covers the
> original move from transformers to `Resolve`.

## Install

Use Python 3.12 or newer. The runtime dependencies are Pydantic 2,
FastAPI and AnyIO. The SQLAlchemy adapter is optional.

```bash
pip install fastbff
pip install 'fastbff[sqlalchemy]'  # for the SQLAlchemy example
```

To run the development examples from a checkout, use `uv sync --locked`.

## Quickstart

Save this example as `example.py`. Both routes return three teams with
their owners. Each HTTP request runs `fetch_users` once with IDs 10 and 20.

```python
from typing import Annotated
from typing import TypedDict

from fastapi import Depends
from fastapi import FastAPI
from pydantic import BaseModel

from fastbff import EntityQuery
from fastbff import FastBFF
from fastbff import Query
from fastbff import QueryExecutor
from fastbff import QueryRouter
from fastbff import Resolve
from fastbff import SyncQueryExecutor

router = QueryRouter()


class User(BaseModel):
    id: int
    name: str


class FetchUsers(EntityQuery[int, User]):
    ids: frozenset[int]


@router.queries
async def fetch_users(query: FetchUsers) -> dict[int, User]:
    return {i: User(id=i, name=f'user-{i}') for i in query.ids}


class Team(BaseModel):
    id: int
    owner: Annotated[User | None, Resolve(FetchUsers)]


class TeamRow(TypedDict):
    id: int
    owner: int


class FetchTeams(Query[list[Team]]):
    pass


@router.queries(FetchTeams)
def fetch_teams() -> list[TeamRow]:
    return [
        {'id': 1, 'owner': 10},
        {'id': 2, 'owner': 20},
        {'id': 3, 'owner': 10},
    ]


bff = FastBFF()
bff.include_router(router)
api = FastAPI()


@api.get('/teams')
async def teams(
    executor: Annotated[QueryExecutor, Depends(bff.executor_for(FetchTeams))],
) -> list[Team]:
    return await executor.fetch(FetchTeams())


@api.get('/teams-sync')
def teams_sync(
    executor: Annotated[SyncQueryExecutor, Depends(bff.sync_executor_for(FetchTeams))],
) -> list[Team]:
    return executor.fetch(FetchTeams())
```

Run `uv run --with uvicorn uvicorn example:api` from the checkout.
The first item from `GET /teams` is
`{"id": 1, "owner": {"id": 10, "name": "user-10"}}`.

## Queries and results

`Query[T]` declares the type that `fetch` returns. Choose the decorator
according to the handler's parameters.

| Handler | Registration |
| --- | --- |
| Accepts a query object | `@bff.queries` with one concrete query parameter |
| Needs only dependencies or takes no parameters | `@bff.queries(FetchTeams)` |
| Loads entities by ID | `@bff.queries` with an `EntityQuery[K, V]` parameter |

The same rules apply to `@router.queries`. Omitting both the query
parameter and the explicit query type raises `QueryRegistrationError`
at registration time.

Register handlers directly on the app or collect them in a `QueryRouter`.
`include_router` checks the whole bundle before adding any handler. A
duplicate query or function fails registration. Declare types and
dependencies at module scope when using postponed annotations so Python
can resolve their names.

A handler must annotate its return value. It can return `T` directly or
provide mappings in place of Pydantic models, including a single row,
optional row, list or dictionary of rows. In the example, `TeamRow.owner`
is an integer and `Team.owner` is a resolved user. Raw rows can use
`TypedDict`, `dict` or a mapping type. The executor validates the final
result using Pydantic's `TypeAdapter` for `T`, including scalar constraints
and models without relations. Normal Pydantic coercion and instance
revalidation rules apply. Validation failures retain field paths and
allow a later retry.

### Semantic ID checks

Use the same `typing.NewType` declaration on a raw `TypedDict` column and
its `EntityQuery` key. For example, `UserId = NewType("UserId", int)`
distinguishes an owner ID from a `TeamId`, even when both use integers.
If both declarations are semantic IDs and disagree, provider compilation
raises `ResolveRegistrationError` with the field, column and loader.
FastBFF follows string validation aliases and nested typed rows. Plain
integers and untyped mappings keep the regular key normalization rules.
The same check applies when `Ancestor` and `Collect` pass semantic IDs
between model fields, including elements of homogeneous collections.
The check compares annotations. It cannot detect mislabeled integer values.

### How relations work

A provider compiles an immutable plan for its selected queries. It follows
nested Pydantic fields, including recursive models, without attaching
state to the DTO classes. At dispatch, FastBFF visits one depth of the raw
response tree at a time. Relations on a parent run before relations on
its children, even when the child field appears first in the model.
Compatible fields using the same ID-only entity query share a batch
across the page and across branches at that depth. For example, open
tickets with owners `{10, 20}` and closed tickets with owners `{20, 30}`
load `{10, 20, 30}` once. Each list keeps its own order and duplicates.

The renderer fills copies of the rows, then runs calculations from the
leaves up. A parent can aggregate completed children. Already constructed
DTOs skip relation loading. Keep raw input trees finite. Each separate
query result has its own traversal and validation boundary.
FastBFF snapshots one-shot iterators consumed during composition so
multiple branches can read them in the same traversal. Supply fresh
iterators for a new query result. The traversal uses an explicit stack
of levels for calculations. Final model validation still follows
Pydantic's recursion limits.

- `Resolve(FetchUsers)` targets a registered entity query. Its only required
  input can be the ID collection. Keys are normalized to the entity key type
  before collection and lookup. By default FastBFF reads the field's
  validation key and replaces the value in a copy of the row. A typed
  source can use the field name in place of a string validation alias when
  the model allows name validation.
- Use `Resolve(FetchUsers, source='owner_id')` to read a raw column and
  write the resolved value to the field's own validation key. Several fields
  can read the same column. Declare `owner_id` on the view to expose it.
  Otherwise a lookup-only column is removed before validation, even with
  `extra='allow'`. Each resolved field needs a distinct validation key.
- A missing scalar key produces `None`. Use an optional field to accept it.
  Collection fields keep order and duplicates, skipping null and absent
  keys. An omitted field with a default keeps that default.
- For a field of type `list[Member]`, a loader returning one `Member`
  per key reads a collection of keys. A loader declared as
  `EntityQuery[HouseholdId, list[Member]]` reads one household key and
  returns the entire group. A missing group or null key produces `[]`.
  A field of type `list[list[Member]]` reads multiple household keys and
  keeps the groups separate. The same rules apply to resolvers with a
  typed mapping return. Untyped resolvers keep the one-key-per-item behavior.
- `Resolve(resolver=fn)` accepts a sync or async callable. Its first
  positional argument is the frozenset of keys. It returns a mapping from
  those keys to values. Use this form to supply extra inputs such as a
  tenant or to apply custom filtering.

For example, the following resolver uses the request executor to fetch
users and keeps only even IDs.

```python
async def even_owners(ids: frozenset[int], executor: QueryExecutor) -> dict[int, User]:
    users = await executor.fetch(FetchUsers(ids=ids))
    return {key: user for key, user in users.items() if key % 2 == 0}


class FilteredTeam(BaseModel):
    owner: Annotated[User | None, Resolve(resolver=even_owners)]
```

The call inside `even_owners` is dynamic. Include `FetchUsers` explicitly
in the route's provider along with the page query that uses `FilteredTeam`.

### Calculate fields from other values

`Derive(fn)` runs a synchronous calculation once per mapping row. The
function's named parameters declare its inputs. A parameter matching a
field name reads that field after relation loading, including a result
from another calculation. Other parameters read raw columns by name.
Projections select those columns and remove private inputs before response
validation. An omitted argument can use a default on the function.

FastBFF orders calculations by dependency and rejects cycles when building
the provider. A shared intermediate can use `Field(exclude=True)` to stay
out of the response. `explain()` shows the calculation order and prefixes
raw inputs with `row.`.

Pydantic validates typed function arguments. The response model's defaults,
field validators and model validators run afterwards. Use `@computed_field`
when a property needs the final validated instance. Keep calculations
short and free of side effects. Put I/O in a query or batch resolver.

This example extends the quickstart. A team keeps its ID and uses the
same column to fetch its members. The calculation reads the raw owner ID
and the resolved members. It can appear before `members` in the class.

```python
from fastbff import Derive


class MembersByTeam(EntityQuery[int, list[User]]):
    ids: frozenset[int]


@bff.queries
async def load_members(query: MembersByTeam) -> dict[int, list[User]]:
    groups = {1: [User(id=10, name='Ana')], 2: [User(id=30, name='Lee')]}
    return {key: groups[key] for key in query.ids if key in groups}


def includes_owner(owner: int, members: list[User]) -> bool:
    return any(user.id == owner for user in members)


class Roster(BaseModel, extra='forbid'):
    id: int
    owner_is_member: Annotated[bool, Derive(includes_owner)]
    members: Annotated[list[User], Resolve(MembersByTeam, source='id')]


rosters = bff.project(FetchTeams, into=Roster)


@api.get('/rosters')
async def team_rosters(ex: Annotated[QueryExecutor, Depends(rosters.provider)]) -> list[Roster]:
    return await rosters.fetch(ex, FetchTeams())
```

The three rows use one `MembersByTeam` call. Team 3 has no group, so
its response is `{"id": 3, "owner_is_member": false, "members": []}`.
The original owner loader is outside this view's plan.

### Inherit a value from a parent

Annotate a child field with `Ancestor('name')` to read the nearest
enclosing model that declares `name`. Use `Ancestor()` when both fields
have the same name. The source must be a declared model field. Use the
Python field name even when its input has a validation alias. Extra raw
keys cannot supply or override the inherited value.

The source can be a local value, an inherited value or a completed
relation. A child can use the value in a calculation or as a lookup key.
For example, `team_id: Annotated[int, Ancestor('id')] = Field(exclude=True)`
makes the enclosing ID available to `Resolve(Managers, source='team_id')`
without exposing it in the serialized child. The destination's validation
key is the effective lookup column.

Inheritance stops at each query boundary. A required field needs a source
on every path. Give it a default if the model can also occur at the root.
When the nearest source is absent, the child's default applies at final
validation. Parent defaults and calculations are unavailable during
descent. A declaration that reads an unfinished parent calculation or
nested branch fails at setup.

### Collect completed child values

`Collect('sprints.tickets.label')` gathers values for each parent after
the child calculations finish. The path uses declared Python field names.
FastBFF checks each segment when building the provider and follows string
validation aliases on raw rows. It flattens collection fields in iteration
order, skips null or absent values and keeps duplicates. A list target
receives `[]` when the path has no values. Model defaults on raw rows run
later during final response validation.

Collecting a field performs no additional queries. The path can cross
an already loaded relation or a prebuilt DTO. Use a separate `Derive`
function for business rules such as counting distinct owners. Both
operations participate in the same dependency ordering and cycle checks.
`explain()` shows both the collection path and the calculation inputs.

### Run a nested board through FastAPI

This example extends the quickstart. Open and closed tickets share an
owner lookup. Each ticket inherits the board name, and the board gathers
the finished labels from its open tickets.

```python
from pydantic import Field

from fastbff import Ancestor
from fastbff import Collect
from fastbff import Derive


def ticket_label(board: str, owner: User) -> str:
    return f'{board} / {owner.name}'


class Ticket(BaseModel):
    board: Annotated[str, Ancestor('name')] = Field(exclude=True)
    owner: Annotated[User, Resolve(FetchUsers, source='owner_id')]
    label: Annotated[str, Derive(ticket_label)]


class Board(BaseModel):
    name: str
    open: list[Ticket]
    closed: list[Ticket]
    open_labels: Annotated[list[str], Collect('open.label')]


class ReadBoard(Query[Board]):
    pass


@bff.queries(ReadBoard)
async def read_board() -> dict:
    return {
        'name': 'Support',
        'open': [{'owner_id': 10}, {'owner_id': 20}],
        'closed': [{'owner_id': 20}, {'owner_id': 30}],
    }


@api.get('/board')
async def board(ex: Annotated[QueryExecutor, Depends(bff.executor_for(ReadBoard))]) -> Board:
    return await ex.fetch(ReadBoard())
```

Calling `/board` fetches users 10, 20 and 30 in one batch. The response
includes `"open_labels": ["Support / user-10", "Support / user-20"]`.
The closed tickets use the same users without contributing labels to
that list. The intermediate `board` field stays out of the ticket JSON.

## Project one handler into different responses

Use `bff.project(Source, into=View)` during route setup. A handler that
returns a mapping, a list of mappings or either optional shape can serve
multiple Pydantic models. For example, add these routes to the quickstart.

```python
class TeamSummary(BaseModel):
    id: int


summary = bff.project(FetchTeams, into=TeamSummary)
detail = bff.project(FetchTeams, into=Team)


@api.get('/team-summaries')
async def summaries(
    ex: Annotated[QueryExecutor, Depends(summary.provider)],
) -> list[TeamSummary]:
    return await summary.fetch(ex, FetchTeams())


@api.get('/team-details')
def details(
    ex: Annotated[SyncQueryExecutor, Depends(detail.sync_provider)],
) -> list[Team]:
    return detail.fetch_sync(ex, FetchTeams())
```

The summary selects `id` and skips the user loader and its dependencies.
The detail view batches owners. `detail.explain()` shows both the selected
columns and the dependencies. Add `include=(OtherQuery,)` to `project`
for a fetch made dynamically by the handler or a custom resolver.

Each projection invokes the original handler with the original query
parameters. It selects the view's top-level columns from the raw rows,
resolves relations and validates the **selected view** directly. Validators
and relations belonging only to the original response model do not run.
Keep authorization shared by all views in the source handler or its
dependencies. Use a string validation alias for a different source column.
Use raw mapping handlers for projection. Already constructed models and
entity queries are unsupported as projection sources.

Pass the matching executor to `view.fetch` or `view.fetch_sync`. Ordinary
`executor.fetch` keeps the source query's original result type on regular
providers. Each view has its own request cache. Registering the same view
again reuses its provider. Use `mock.stub_projection(summary, results)` to
stub a single view independently of `mock.stub_query`. Pass the complete
response. The mock validates its shape when installing the stub and runs
no source or relation handlers.

### Discover one-hop relations

To keep a response model independent of its loader, supply an explicit
set of candidates with `via`. This example builds on the quickstart's
`User`, `Query`, `EntityQuery` and `FastBFF` imports.

```python
from typing import NewType

from pydantic import Field

UserId = NewType('UserId', int)


class Directory(EntityQuery[UserId, User]):
    ids: frozenset[UserId]


class Record(TypedDict):
    owner_id: UserId
    reviewer_id: UserId


class ReadTeams(Query[list[Record]]):
    pass


class Card(BaseModel):
    owner: User = Field(validation_alias='owner_id')
    reviewer: User = Field(validation_alias='reviewer_id')


@bff.queries
async def directory(q: Directory) -> dict[UserId, User]:
    return {i: User(id=i, name=f'user-{i}') for i in q.ids}


@bff.queries(ReadTeams)
async def records() -> list[Record]:
    return [{'owner_id': UserId(10), 'reviewer_id': UserId(20)}]


cards = bff.project(ReadTeams, into=Card, via=(Directory,))


@api.get('/cards')
async def team_cards(ex: Annotated[QueryExecutor, Depends(cards.provider)]) -> list[Card]:
    return await cards.fetch(ex, ReadTeams())
```

Both roles share one `Directory` batch. A top-level field selects a
`TypedDict` column by name or string validation alias. FastBFF matches
its exact `NewType` key and the target value type, including collection
items. A local field can keep the ID or expose its underlying type.
Zero or multiple eligible loaders fail at setup. A loader that needs
additional required query inputs must be called by a custom resolver.
Explicit `Resolve` links take precedence. Only selected candidates and
declared dependencies enter the provider. Use explicit links for nested
relations. No lookup is inferred from a plain `int` or `str`.

## FastAPI integration

### Route-specific providers

For most endpoints use `Depends(bff.executor_for(FetchTeams))` or
`Depends(bff.sync_executor_for(FetchTeams))` as in the quickstart. Register
handlers before declaring these routes. FastAPI sees the selected graph
when building the route, including its body, headers and security schemes
in OpenAPI. No `mount()` call is needed for direct providers.

The graph contains the specified queries, transitive `Resolve(QueryType)`
targets and their resolver dependencies. FastAPI resolves that graph
before the endpoint runs. For any call to `executor.fetch(...)` made
inside a handler or custom resolver, list the additional query as a root,
for example `bff.executor_for(FetchTeams, FetchUsers)`. An out-of-scope
fetch raises `QueryNotRegisteredError`.

The same set of roots reuses its provider even if the order changes.
With FastAPI's default dependency caching, its sync and async facades
share one executor per request. Different root sets have independent
result caches. FastAPI can still reuse a common dependency across them.

### Existing app-wide providers

For class-based injection, call `bff.mount(api)` during application
setup and use `Depends(QueryExecutor)` or `Depends(SyncQueryExecutor)`.
This installs overrides that include every registered handler and
resolver. Even unrelated dependencies can run on a route using this
provider. The class signature alone cannot advertise their input
requirements in OpenAPI. Use a direct provider for body parameters,
route-specific headers or security requirements.

`bff.finalize()` returns the full provider and validates the registry.
Adding a handler causes the next finalization to build a new snapshot.
Mount again to publish that snapshot on each host. Providers already
used directly by routes keep their original graph.

### Dependencies and overrides

Use `Annotated[Service, Depends(factory)]` or a `Depends` default in
handlers and resolvers. FastAPI controls dependency caching, `Security`
scopes, overrides and teardown. A parameter typed `QueryExecutor`
receives the current executor. Use an async handler for nested fetches.

FastAPI resolves each `Depends(factory, use_cache=False)` parameter
separately when it injects the executor. Subsequent `fetch()` calls on
that executor reuse the values it received.

- `api.dependency_overrides[factory] = replacement` works for both styles.
  To replace a specific executor, use the callable returned by
  `bff.executor_for(...)` as the key.
- `bff.bind(factory, replacement)` also updates every app already mounted
  by this instance. Binding `Annotated[Service, Depends(Service)]` uses
  `Service` as the key. For a separate factory, bind the factory itself.
- `bff.dependency_overrides` implements FastAPI's
  `dependency_overrides_provider` interface. `mount` copies these entries
  into the host's existing dictionary, replacing matching keys and
  preserving unrelated entries. Direct edits to the FastBFF dictionary
  require another mount. Explicit executor overrides survive finalization.

FastAPI versions that support [lifespan dependencies](https://fastapi.tiangolo.com/advanced/lifespan/)
can create an application pool once with `Depends(get_pool, scope='lifespan')`.
Mount and install overrides before startup. A later override of the pool
takes effect on the next startup. In tests, use `with TestClient(api)`.
Use a request-scoped dependency to obtain a session from that pool.

To share a [dependency concurrency limit](https://fastapi.tiangolo.com/advanced/advanced-dependencies/#limit-dependency-concurrency)
on supported FastAPI versions, reuse the **same** `Depends` object, for
example in an `Annotated` alias. With `yield` the limit covers cleanup.
It is local to the worker process and event loop. It does not serialize
operations on a shared session inside a single request.

## Concurrency and resource ownership

fastbff uses an asyncio event loop. Async handlers and resolvers run
directly on it. Sync callables run in AnyIO workers with a separate
allowance of 40 per loop, so synchronous HTTP endpoints can still get
work done when all of Starlette's default worker slots are occupied.
The sync facade uses `anyio.from_thread.run` and belongs in a sync
FastAPI endpoint. Successive calls can run on different worker threads.

**Relation fields run sequentially by default.** This lets one request
reuse a dependency that requires sequential access. It does not provide
thread affinity. A thread-bound resource must be created, used and
closed in the same worker call, or replaced with a suitable async driver.

Set `FastBFF(parallel=True)` to overlap independent fields only when all
shared resources allow concurrent access. Use separate sessions for
overlapping database operations. The same rule applies when your code
starts concurrent `fetch` calls. A failed parallel branch cancels its
siblings and waits for cleanup. A running sync operation must finish
before its dependencies are released, so set I/O timeouts in your client.
A single error keeps its original type. Multiple failures can arrive as
an `ExceptionGroup`.

## Caching and entity queries

`Query[T]` caches a completed result by query class, field values and
extras, including fields excluded from serialization. Nested models,
dataclasses and common containers are normalized by value with their
runtime types. A plain `Query[dict[K, V]]` uses this call cache too.

`EntityQuery[K, V]` reserves individual keys. After a request for
`{1, 2, 3}`, asking for `{2, 3, 4}` loads only `{4}`, even when key 2
was absent. Disjoint loads can proceed independently. Only requested IDs
are published. All other fields, such as a tenant or locale, separate
the cache buckets.

Declare `ids: frozenset[K]` or one unambiguous supported collection of
`K`. A field named `ids` takes precedence. The handler receives only the
missing keys. Treat them as a set even if the input uses a list. A
query-form relation requires that field validation preserve the collected
keys. Choose a custom resolver for transformations.

Sibling batching requires that a key's result be independent of other
keys in the batch. Set `batch_fields = False` on an entity query to keep
its field calls separate. Queries with additional input fields, ID
collections with a declared minimum or maximum length and custom resolvers stay
separate automatically. The request cache still reuses overlapping IDs.

Set `max_batch_size = 100` on an entity query to limit each backend call
to 100 missing IDs. Chunks run sequentially and publish their results to
the request cache together after all chunks validate. The limit applies
to direct fetches too. A Pydantic length constraint instead checks the
entire input when constructing the query.

Override `cache_key()` for a custom value-based identity. Include every
input that changes results, including authorization context represented
on the query. The executor supplies the concrete query type. For an
entity query, omit the IDs because the entity cache tracks them separately.

```python
class Search(Query[list[User]]):
    tenant: int
    term: str

    def cache_key(self) -> tuple[int, str]:
        # Only appropriate when the backend applies the same normalization.
        return self.tenant, self.term.casefold()
```

Concurrent fetches can share work. Cancelling a waiting task leaves the
producer running. Cancelling the producer cancels its waiters and releases
the reservation for a retry. Failed work is never stored as a successful
result. A fetch that would wait for its own unfinished result raises
`QueryCycleError`. Keep executors request-local and treat cached objects
as shared values.

## SQLAlchemy projections

Use `SqlalchemyConverter` with a configured synchronous `Session`. For
the quickstart's `TeamRow`, a projection using an existing SQLAlchemy
`teams_table` can return rows like this.

```python
from sqlalchemy import Table
from sqlalchemy import select
from sqlalchemy.orm import Session

from fastbff.sqlalchemy import SqlalchemyConverter


def read_teams(session: Session, teams_table: Table) -> list[TeamRow]:
    statement = select(teams_table.c.id, teams_table.c.owner_id.label('owner'))
    converter = SqlalchemyConverter(session)
    return converter.execute_all(statement, row_type=TeamRow)
```

`execute_all(statement)` returns dictionaries. Passing `row_type=TeamRow`
validates each mapping against that raw row contract. `execute_one`
returns the first row or `None`. The legacy `return_type` argument is
deprecated and still returns dictionaries. The executor resolves and
validates the final DTO. The [sample application](integration_tests/sample_app.py)
shows the full session dependency, mappings and routes.

### Select columns and paginate at the source

Declare a `SourceSelection` parameter on a query handler to receive the
raw column names for the active view. This also works for HTTP clients
that accept a list of fields. Ordinary fetches receive `columns=None`,
which asks for the handler's full row. FastBFF supplies the selection
internally and keeps it out of OpenAPI.

With the quickstart and `TeamSummary` above, pass a SQLAlchemy table and
session factory to this function once during setup.

```python
from collections.abc import Callable

from pydantic import Field
from sqlalchemy import Table
from sqlalchemy.orm import Session

from fastbff import Projection
from fastbff import SourceSelection
from fastbff.sqlalchemy import SqlalchemyConverter
from fastbff.sqlalchemy import select_page


class TeamSlice(TypedDict, total=False):
    id: int
    owner_id: int
    region: str


class BrowseTeams(Query[list[TeamSlice]]):
    region: str
    offset: int = Field(default=0, ge=0)


def team_pages(
    teams: Table,
    sessions: Callable[[], Session],
) -> Projection[BrowseTeams, list[TeamSummary]]:
    @bff.queries
    def browse(q: BrowseTeams, selection: SourceSelection) -> list[TeamSlice]:
        statement = select_page(
            teams,
            selection,
            columns=('id', 'owner_id', 'region'),
            filters={'region': q.region},
            order_by=('id',),
            limit=20,
            offset=q.offset,
        )
        with sessions() as session:
            return SqlalchemyConverter(session).execute_all(statement, row_type=TeamSlice)

    return bff.project(BrowseTeams, into=TeamSummary)
```

The summary selects only `id`. SQL can still filter on `region`. A view
with a relation reading `owner_id` also selects that key. `total=False`
allows different raw columns per view. The output model validates the
required fields. Keep variable filters, sort options and page boundaries
on the query so they participate in cache identity.

`columns` lists the raw columns the handler allows. `select_page` accepts
a table, join or explicit subquery. Use `.where(...)` on its result for
additional predicates such as tenant restrictions. Filters use equality
with bound values or `IS NULL`. Prefix a sort key with `-` for descending
order. Pagination requires ordering. Include a unique tie breaker.

Unknown columns, missing relation keys and operations on resolved fields
or nested paths raise `SourceSelectionError` before execution. If the sort
key is a remote owner's name, limiting the source before resolving names
could change which teams make the page. Use a source that can perform
that sort or paginate after resolving the complete candidate set.

## Testing

Use `QueryExecutorMock(strict=True)` for isolated tests. It raises
`UnstubbedQueryError` before any unstubbed handler can run.

```python
import asyncio

from fastbff import QueryExecutorMock

# Arrange
mock = QueryExecutorMock(strict=True)
mock.stub_query(FetchUsers, {10: User(id=10, name='test')})

# Act
result = asyncio.run(mock.fetch(FetchUsers(ids=frozenset({10}))))

# Assert
assert result[10].name == 'test'

mock.reset_mock()
```

For partial mocks, use `QueryExecutorMock.create(bff.query_annotations)`.
Unstubbed queries then fall through to registered handlers by default.
Stubs also apply when reached through a relation. Set stubs between
fetches. Replacing a stub drops earlier results, including rendered
parents. `reset_mock()` drops stubs and both cache layers.

For standalone handlers with no injected dependencies, use
`QueryExecutor.create(bff.query_annotations)`. Direct construction
uses the supplied mapping and performs no FastAPI dependency resolution.
Exercise request dependencies through `TestClient` or an ASGI client.

## Inspect a query plan

`bff.explain(FetchTeams)` describes the same graph as
`bff.executor_for(FetchTeams)`. It runs no handlers or dependency factories.
Omit the roots to inspect the full registry.

```python
# Arrange
plan = bff.explain(FetchTeams)

# Act
print(plan)
dependents = plan.dependents_of(FetchUsers)
metadata = plan.to_dict()  # JSON-compatible, with qualified type names

# Assert
assert dependents == (FetchTeams,)
```

The immutable `QueryPlan` lists query handlers, directly injected parameter
names and the model fields leading to relations. Recursive models appear
once per query. A handler or resolver with a `QueryExecutor` can issue
dynamic fetches. Include their targets as explicit roots. Reverse lookups
follow only declared links.

## Execution events

Pass a fast, synchronous callback to `FastBFF(on_event=...)` or
`QueryExecutor.create(..., on_event=...)`. Use it to measure how much
work a page actually triggers.

```python
from fastbff import ExecutionEvent
from fastbff import QueryEvent


def report(event: ExecutionEvent) -> None:
    if isinstance(event, QueryEvent):
        print(event.query_type.__name__, event.cache, event.missing, event.status)
    else:
        print(event.model.__name__, event.field, event.batch_size, event.status)


instrumented = FastBFF(on_event=report)
instrumented.include_router(router)
```

A `QueryEvent` describes each real fetch, including cache hits, misses,
shared work and partial batches. Entity counts report distinct requested
keys, newly claimed keys and keys already in flight. A `ResolveEvent`
describes one relation field, including an empty one. Fields that share
a batch report their own key counts and the same elapsed time. Both events carry
duration in seconds, status and the exception class on failure. They
exclude inputs, IDs, results and error messages. Ordinary observer
exceptions are logged and leave dispatch results unchanged.

### Profile a request

Use `profile()` in a route or a test to check exactly which operations ran.
Here is a test for the `Card` view above with a fresh request cache.

```python
from fastbff import ExecutionProfile
from fastbff import profile


async def check_cards() -> ExecutionProfile:
    # Arrange
    ex = cards.provider()

    # Act
    with profile() as trace:
        await cards.fetch(ex, ReadTeams())
        await cards.fetch(ex, ReadTeams())

    # Assert
    assert trace.calls_for(ReadTeams) == 1
    assert trace.calls_for(Directory) == 1
    (batch,) = trace.queries_for(Card, 'owner')
    assert batch.requested == 2
    assert trace.queries_for(Card, 'reviewer') == (batch,)
    return trace
```

`trace.spans` lists completed operations in start order. A span contains
one query event or all the field events sharing a resolution step.
`parent_id` points to the enclosing span. `queries_for` returns the direct
fetches made during that field's resolution, including dynamic ones.
`QueryEvent.handler_calls` counts handler attempts. A cache hit or a
waiter makes zero calls. A split batch can make several. Instrument the
handler separately to count the network requests it makes.

The context manager works with async and sync execution and with existing
observers. Each scope collects its own child tasks. Nested scopes are
independent. Only operations completed inside the scope are retained.
`trace.to_dict()` produces JSON-compatible metadata with relative start
times, counts and qualified class names. It excludes payloads and IDs.

## Errors

Library-specific errors derive from `FastBFFError`.

| Error | What to check |
| --- | --- |
| `QueryRegistrationError` | Query parameter, return annotation, entity ID shape, duplicates or missing injected inputs |
| `ResolveRegistrationError` | Relation declaration, target registration or batch callable signature |
| `QueryNotRegisteredError` | Registration and the provider's explicit roots |
| `CacheKeyError` | Recursive or unsupported cache identity |
| `QueryCycleError` | Fetches waiting on each other's unfinished work |
| `ResolveError` | Invalid row shape, cyclic input, changed IDs or invalid resolver mapping |
| `SourceSelectionError` | Allowed source columns, local filters, ordering and page bounds |
| `UnstubbedQueryError` | Missing stub in a strict mock |

`RegistrationError` covers both registration errors. Pydantic validation
errors, HTTP exceptions and handler failures retain their native types.
Exception notes identify the query and relation field where applicable.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full check matrix.

```bash
uv sync --locked
uv run pytest --cov=fastbff --cov-report=term-missing
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pre-commit install
```

## License

MIT
