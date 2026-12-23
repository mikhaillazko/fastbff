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


def test_explain_empty_registry_preserves_parallel_setting():
    app = FastBFF(parallel=True)

    plan = app.explain()

    assert plan == QueryPlan((), (), True)


@pytest.fixture()
def page_app():
    app = FastBFF(parallel=True)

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

    app.executor_for(_Page)
    return app


def test_explain_uses_the_compiled_provider_without_running_handlers_or_dependencies(page_app):
    plan = page_app.explain(_Page)

    assert plan.roots == (_Page,)
    assert plan.parallel
    page_step, users_step, names_step = plan.queries
    assert page_step.handler.dependencies == ('db',)
    assert users_step.handler.uses_executor
    assert not names_step.handler.uses_executor
    children, owner = page_step.fields
    assert children.collection
    assert children.nested is _Node
    assert (owner.source, owner.query_type) == ('owner_id', _Users)
    assert page_app.dependency_overrides == {}


@pytest.mark.parametrize(('query', 'expected'), [(_Names, (_Page, _Users)), (_Other, ())])
def test_plan_lists_dependents(page_app, query, expected):
    plan = page_app.explain(_Page)

    dependents = plan.dependents_of(query)

    assert dependents == expected


def test_plan_text_describes_sources_and_dynamic_dependencies(page_app):
    plan = page_app.explain(_Page)

    description = str(plan)

    assert '_Node.owner from owner_id -> _Users' in description
    assert 'dynamic' in description
    assert 'private' not in description


def test_plan_serializes_query_types_as_qualified_names(page_app):
    plan = page_app.explain(_Page)

    encoded = json.loads(json.dumps(plan.to_dict()))

    assert encoded['queries'][0]['fields'][1]['query_type'].endswith('._Users')


def test_plan_fields_are_frozen(page_app):
    plan = page_app.explain(_Page)
    owner = plan.queries[0].fields[1]

    with pytest.raises(FrozenInstanceError):
        owner.field = 'changed'


def _other() -> int:
    return 2


def test_unrelated_registration_preserves_the_scoped_provider_and_plan(page_app):
    provider = page_app.executor_for(_Page)
    plan = page_app.explain(_Page)

    page_app.queries(_Other)(_other)
    current_provider = page_app.executor_for(_Page)
    current_plan = page_app.explain(_Page)

    assert current_provider is provider
    assert current_plan == plan
    assert page_app.dependency_overrides == {}


def test_explain_normalizes_duplicate_and_reordered_roots(page_app):
    page_app.queries(_Other)(_other)
    expected = page_app.explain(_Page, _Other)

    plan = page_app.explain(_Other, _Page, _Other)

    assert plan == expected


def test_explain_without_roots_includes_the_full_registry(page_app):
    page_app.queries(_Other)(_other)

    plan = page_app.explain()

    assert plan.roots == (_Page, _Users, _Names, _Other)
    assert page_app.dependency_overrides == {}


def test_explain_rejects_missing_query(app):
    with pytest.raises(QueryNotRegisteredError):
        app.explain(_Other)


def test_explain_resolver_dependencies(app):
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
