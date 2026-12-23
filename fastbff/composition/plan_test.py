"""Plan response types once per definition, with no global model state."""

import asyncio
from typing import Annotated

import pytest
from pydantic import BaseModel
from pydantic import Field

from fastbff import EntityQuery
from fastbff import Query
from fastbff import Resolve
from fastbff import ResolveError
from fastbff import ResolveRegistrationError
from fastbff.composition.plan import classify_render


class Tree(BaseModel):
    children: list['Tree'] = Field(default_factory=list)


class Names(EntityQuery[int, str]):
    ids: frozenset[int]


class Folder(BaseModel):
    children: list['Child'] = Field(default_factory=list)
    owner: Annotated[str, Resolve(Names)] = Field(validation_alias='owner_id')


class Child(BaseModel):
    parent: Folder | None = None


class GetFolders(Query[list[Folder]]):
    pass


def test_recursive_plain_model_requires_no_rendering(app):
    class Get(Query[Tree]):
        pass

    @app.queries(Get)
    async def get() -> dict:
        return {'children': [{}]}

    ex = app.finalize()()
    assert app.query_annotations[Get].render_target is None
    assert asyncio.run(ex.fetch(Get())) == Tree(children=[Tree()])


def test_back_edges_and_aliases_preserve_shared_rows_without_mutating_the_model(app):
    seen = []

    @app.queries
    async def names(q: Names) -> dict[int, str]:
        seen.append(q.ids)
        return {k: str(k) for k in q.ids}

    child = {'parent': {'owner_id': 3}}
    page = [{'owner_id': i, 'children': [child]} for i in [1, 2]]

    @app.queries(GetFolders)
    async def folders() -> list[dict]:
        return page

    result = asyncio.run(app.finalize()().fetch(GetFolders()))
    assert [row.owner for row in result] == ['1', '2']
    assert [row.children[0].parent.owner for row in result] == ['3', '3']
    assert result[0].children[0].parent.children == []
    assert seen == [{3}, {1, 2}]  # children precede owner in declaration order
    assert page[0]['owner_id'] == 1
    assert not any(name.startswith('__fastbff_') for model in [Folder, Child] for name in vars(model))


def test_cyclic_input_is_distinct_from_a_recursive_schema(app):
    @app.queries
    async def names(q: Names) -> dict[int, str]:
        return {n: str(n) for n in q.ids}

    @app.queries(GetFolders)
    async def folders() -> list[dict]:
        root = {'owner_id': 1}
        root['children'] = [{'parent': root}]
        return [root]

    with pytest.raises(ResolveError, match='Cyclic raw row'):
        asyncio.run(app.finalize()().fetch(GetFolders()))


def test_multiple_markers_fail_with_field_name():
    class Bad(BaseModel):
        name: Annotated[str, Resolve(Names), Resolve(Names)]

    with pytest.raises(ResolveRegistrationError, match='Bad.name'):
        classify_render(Bad)


def test_missing_forward_reference_reports_the_model():
    class Incomplete(BaseModel):
        value: 'UnknownTarget'  # noqa: F821 - deliberately unresolved

    with pytest.raises(ResolveRegistrationError, match='Incomplete'):
        classify_render(Incomplete)
