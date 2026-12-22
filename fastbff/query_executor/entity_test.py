"""Contract checks for entity queries and their raw relation keys."""

import asyncio
from typing import Annotated

import pytest
from pydantic import BaseModel
from pydantic import Field
from pydantic import field_validator

from fastbff import EntityQuery
from fastbff import Query
from fastbff import QueryRegistrationError
from fastbff import Resolve
from fastbff import ResolveError
from fastbff import ResolveRegistrationError


class _Users(EntityQuery[int, str]):
    ids: frozenset[int]


def test_parameterless_entity_handler_is_rejected(app):
    with pytest.raises(QueryRegistrationError, match='requires a query parameter'):

        @app.queries(_Users)
        async def handler() -> dict[int, str]:
            return {}


@pytest.mark.parametrize('bad_type', [int, str, set[str], tuple[int], dict[int, int]])
def test_invalid_entity_ids_are_rejected(app, bad_type):
    class Bad(EntityQuery[int, str]):
        ids: bad_type

    with pytest.raises(QueryRegistrationError, match='ids field'):

        @app.queries
        def handler(q: Bad) -> dict[int, str]:
            return {}


def test_unknown_ids_field_is_ambiguous(app):
    class Bad(EntityQuery[int, str]):
        users: set[int]
        groups: set[int]

    with pytest.raises(QueryRegistrationError, match='unambiguous'):

        @app.queries
        def handler(q: Bad) -> dict[int, str]:
            return {}


def test_direct_resolve_rejects_unsatisfied_required_fields(app):
    class Scoped(_Users):
        tenant: str

    class Team(BaseModel):
        name: Annotated[str, Resolve(Scoped)]

    class Get(Query[Team]):
        pass

    @app.queries
    def users(q: Scoped) -> dict[int, str]:
        return {}

    @app.queries(Get)
    def get() -> dict:
        return {'name': 1}

    with pytest.raises(ResolveRegistrationError, match='tenant'):
        app.finalize()


def test_key_coercion_matches_scalar_and_one_shot_collection_with_duplicates(app):
    class Customers(EntityQuery[int, str]):
        customers: list[int] = Field(alias='customerIds')

    class Team(BaseModel):
        owner: Annotated[str | None, Resolve(Customers)]
        names: Annotated[list[str], Resolve(Customers)]

    class Get(Query[Team]):
        pass

    seen = []

    @app.queries
    async def users(q: Customers) -> dict[int, str]:
        assert isinstance(q.customers, list)
        seen.append(set(q.customers))
        return {key: str(key) for key in q.customers if key != 404}

    @app.queries(Get)
    async def get() -> dict:
        return {'owner': '7', 'names': iter(['8', '404', '7', 8, None])}

    result = asyncio.run(app.finalize()().fetch(Get()))
    assert result == Team(owner='7', names=['8', '7', '8'])
    assert seen == [{7}, {8, 404}]


def test_changed_entity_keys_do_not_silently_disappear(app):
    class Transform(_Users):
        @field_validator('ids')
        @classmethod
        def transform(cls, values):
            return frozenset(v + 1 for v in values)

    class Team(BaseModel):
        name: Annotated[str | None, Resolve(Transform)]

    class Get(Query[Team]):
        pass

    @app.queries
    def users(q: Transform) -> dict[int, str]:
        return {}

    @app.queries(Get)
    async def get() -> dict:
        return {'name': 1}

    with pytest.raises(ResolveError, match='changed the collected ids'):
        asyncio.run(app.finalize()().fetch(Get()))
