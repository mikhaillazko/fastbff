import json
from dataclasses import FrozenInstanceError
from typing import Annotated

import pytest
from fastapi import Depends
from pydantic import BaseModel
from pydantic import Field

from fastbff import EntityQuery
from fastbff import FastBFF
from fastbff import Query
from fastbff import QueryExecutor
from fastbff import QueryNotRegisteredError
from fastbff import QueryPlan
from fastbff import Resolve


class _Names(EntityQuery[int, str]):
    ids: frozenset[int]


class _Person(BaseModel):
    name: Annotated[str, Resolve(_Names)]


class _Users(EntityQuery[int, _Person]):
    ids: frozenset[int]


class _Node(BaseModel):
    nodes: list['_Node'] = Field(default_factory=list)
    owner: Annotated[_Person, Resolve(_Users)] = Field(validation_alias='owner_id')


class _Page(Query[list[_Node]]):
    pass


class _Other(Query[int]):
    pass


def test_explain_uses_the_compiled_provider_without_running_handlers_or_dependencies():
    app = FastBFF(parallel=True)
    assert app.explain() == QueryPlan((), (), True)

    def private():
        raise AssertionError('no dependencies during inspection')

    @app.queries(_Page)
    def page(db: Annotated[str, Depends(private)]) -> list[dict]:
        raise AssertionError

    @app.queries
    async def users(q: _Users, ex: QueryExecutor) -> dict[int, dict]:
        raise AssertionError

    @app.queries
    def names(q: _Names) -> dict[int, str]:
        raise AssertionError

    provider = app.executor_for(_Page)
    plan = app.explain(_Page)
    assert plan.roots == (_Page,) and plan.parallel
    page_step, users_step, names_step = plan.queries
    assert page_step.handler.dependencies == ('db',)
    assert users_step.handler.uses_executor and not names_step.handler.uses_executor
    children, owner = page_step.fields
    assert children.collection and children.nested is _Node
    assert (owner.source, owner.query_type) == ('owner_id', _Users)
    assert plan.dependents_of(_Names) == (_Page, _Users)
    assert plan.dependents_of(_Other) == ()
    assert '_Node.owner from owner_id -> _Users' in str(plan)
    assert 'dynamic' in str(plan) and 'private' not in str(plan)
    encoded = json.loads(json.dumps(plan.to_dict()))
    assert encoded['queries'][0]['fields'][1]['query_type'].endswith('._Users')
    with pytest.raises(FrozenInstanceError):
        owner.field = 'changed'

    @app.queries(_Other)
    def other() -> int:
        return 2

    assert app.executor_for(_Page) is provider
    assert app.explain(_Page) == plan
    assert app.explain(_Other, _Page, _Other) == app.explain(_Page, _Other)
    assert app.explain().roots == (_Page, _Users, _Names, _Other)
    assert app.dependency_overrides == {}


def test_explain_resolver_dependencies_and_missing_query(app):
    with pytest.raises(QueryNotRegisteredError):
        app.explain(_Other)

    class Labels:
        def __call__(self, keys, ex: QueryExecutor, locale: str = Depends(str)):
            raise AssertionError

    class Item(BaseModel):
        label: Annotated[str, Resolve(resolver=Labels())]

    class Read(Query[Item]):
        pass

    @app.queries(Read)
    def read() -> dict:
        return {}

    plan = app.explain(Read)
    edge = plan.queries[0].fields[0]
    assert edge.resolver.uses_executor
    assert edge.resolver.dependencies == ('locale',)
    assert 'Item.label -> Labels(locale)' in str(plan)
