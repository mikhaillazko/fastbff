"""Check work counts with large pages, recursive DTOs and many registrations."""

from inspect import signature
from typing import Annotated

import pytest
from fastapi import Depends
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from fastbff import EntityQuery
from fastbff import Query
from fastbff import QueryExecutor
from fastbff import Resolve


class _People(EntityQuery[int, str]):
    ids: frozenset[int]


class _Team(BaseModel):
    members: Annotated[list[str], Resolve(_People)]


class _Page(Query[list[_Team]]):
    pass


@pytest.mark.anyio
async def test_ten_thousand_rows_use_one_deduplicated_batch(app):
    # Arrange
    rows = [{'members': [i % 250, 1, 1, 999]} for i in range(10_000)]
    calls = []

    @app.queries
    async def names(query: _People) -> dict[int, str]:
        calls.append(query.ids)
        return {key: str(key) for key in query.ids if key < 250}

    @app.queries(_Page)
    async def teams() -> list[dict]:
        return rows

    executor = app.executor_for(_Page)()

    # Act
    result = await executor.fetch(_Page())

    # Assert
    assert calls == [frozenset(range(250)) | {999}]
    assert len(result) == len(rows)
    assert all(team.members == [str(i % 250), '1', '1'] for i, team in enumerate(result))
    assert rows[-1]['members'] == [249, 1, 1, 999]


class _Node(BaseModel):
    name: Annotated[str, Resolve(_People)]
    child: '_Node | None' = None


class _Tree(Query[_Node]):
    pass


@pytest.mark.anyio
async def test_deep_recursive_page_keeps_one_model_plan_and_reuses_entities(app):
    # Arrange
    calls = []

    @app.queries
    async def names(query: _People) -> dict[int, str]:
        calls.append(query.ids)
        return {key: str(key) for key in query.ids}

    @app.queries(_Tree)
    async def tree() -> dict:
        row = None
        for index in reversed(range(80)):
            row = {'name': index % 4, 'child': row}
        return row

    executor = app.executor_for(_Tree)()

    # Act
    node = await executor.fetch(_Tree())

    # Assert
    assert len(app.query_annotations[_Tree].render_target.fields) == 1
    assert calls == [{0}, {1}, {2}, {3}]
    for index in range(80):
        assert node.name == str(index % 4)
        node = node.child
    assert node is None


@pytest.fixture()
def many_handlers(app):
    calls = []

    def register(index):
        query_type = type(f'Get{index}', (Query[int],), {})

        def dependency():
            calls.append(index)
            return index

        @app.queries(query_type)
        async def handler(value: Annotated[int, Depends(dependency)]) -> int:
            return value

        return query_type

    queries = [register(i) for i in range(250)]
    return queries, calls


def test_scoped_provider_exposes_only_selected_dependencies(app, many_handlers):
    # Arrange
    queries, _ = many_handlers

    # Act
    provider = app.executor_for(queries[249], queries[3])
    full_provider = app.finalize()

    # Assert
    assert len(signature(provider).parameters) == 2
    assert len(signature(full_provider).parameters) == 250


def test_only_selected_dependencies_run_among_hundreds_of_handlers(app, many_handlers):
    # Arrange
    queries, calls = many_handlers
    provider = app.executor_for(queries[249], queries[3])
    app.finalize()
    api = FastAPI()

    @api.get('/')
    async def endpoint(ex: Annotated[QueryExecutor, Depends(provider)]):
        return [await ex.fetch(queries[index]()) for index in (249, 3)]

    # Act
    with TestClient(api) as client:
        response = client.get('/')

    # Assert
    assert response.status_code == 200
    assert response.json() == [249, 3]
    assert calls == [3, 249]
