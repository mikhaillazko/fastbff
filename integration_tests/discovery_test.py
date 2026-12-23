"""Semantic discovery is local to the selected view and its explicit candidate set."""

import asyncio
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

from fastbff import EntityQuery
from fastbff import Query
from fastbff import QueryExecutor
from fastbff import QueryNotRegisteredError
from fastbff import QueryRegistrationError
from fastbff import Resolve
from fastbff import ResolveRegistrationError

UserId = NewType('UserId', int)
TeamId = NewType('TeamId', int)


class _User(BaseModel):
    id: UserId


class _Users(EntityQuery[UserId, _User]):
    ids: frozenset[UserId]


class _AdministrativeUsers(_Users):
    pass


class _Restricted(_Users):
    tenant: str


class _TeamUsers(EntityQuery[TeamId, _User]):
    ids: frozenset[TeamId]


class _Row(TypedDict):
    id: TeamId
    owner_id: UserId | None
    reviewers: list[UserId | None]


class _Teams(Query[list[_Row]]):
    pass


class _Summary(BaseModel):
    id: int


class _Card(_Summary):
    owner: _User | None = Field(validation_alias='owner_id')
    reviewers: list[_User]


def _register(app):
    calls = []

    def admin_header(x_admin: Annotated[str, Header()]):
        raise AssertionError('The unselected dependency must never run')

    @app.queries
    async def users(q: _Users) -> dict[UserId, _User]:
        calls.append(q.ids)
        return {key: _User(id=key) for key in q.ids if key != 99}

    @app.queries
    async def admin(q: _AdministrativeUsers, token: Annotated[str, Depends(admin_header)]) -> dict[UserId, _User]:
        raise AssertionError

    @app.queries
    async def restricted(q: _Restricted) -> dict[UserId, _User]:
        raise AssertionError

    @app.queries
    async def teams(q: _TeamUsers, token: Annotated[str, Depends(admin_header)]) -> dict[TeamId, _User]:
        raise AssertionError

    @app.queries(_Teams)
    async def page() -> list[_Row]:
        return [
            {'id': 1, 'owner_id': 10, 'reviewers': [20, 10, 20, None, 99]},
            {'id': 2, 'owner_id': None, 'reviewers': []},
        ]

    return calls


def test_scope_includes_only_selected_matches_and_combines_roles(app):
    calls = _register(app)
    candidates = (_TeamUsers, _Users, _Restricted)
    summary = app.project(_Teams, into=_Summary, via=(_AdministrativeUsers, _Users))
    view = app.project(_Teams, into=_Card, via=candidates)
    assert app.project(_Teams, into=_Card, via=(_Users, _Restricted, _TeamUsers, _Users)) is view
    assert [q.query_type for q in summary.explain().queries] == [_Teams]
    loader, root = view.explain().queries
    assert loader.query_type is _Users and root.query_type is _Teams
    assert [(edge.source, edge.inferred) for edge in root.fields] == [('owner_id', True), ('reviewers', True)]
    assert '[inferred]' in str(view.explain())
    assert not _Card.model_fields['owner'].metadata

    api = FastAPI()

    @api.get('/')
    async def page(ex: Annotated[QueryExecutor, Depends(view.provider)]) -> list[_Card]:
        return await view.fetch(ex, _Teams())

    assert 'parameters' not in api.openapi()['paths']['/']['get']
    with TestClient(api) as client:
        assert client.get('/').json() == [
            {'id': 1, 'owner': {'id': 10}, 'reviewers': [{'id': 20}, {'id': 10}, {'id': 20}]},
            {'id': 2, 'owner': None, 'reviewers': []},
        ]
    assert calls == [{10, 20, 99}]


def test_inferred_relation_cannot_overwrite_a_local_id_field(app):
    calls = _register(app)

    class _Overlapping(BaseModel):
        owner_id: UserId | None
        owner: _User | None = Field(validation_alias='owner_id')

    with pytest.raises(ResolveRegistrationError, match=r'_Overlapping.owner_id.*_Overlapping.owner.*distinct'):
        app.project(_Teams, into=_Overlapping, via=(_Users,))
    assert not calls
    assert app.project(_Teams, into=_Card, via=(_Users,)).explain().roots == (_Teams,)


def test_typed_name_fallback_matches_the_projection_and_plan(app):
    calls = _register(app)

    class _Alternate(BaseModel, populate_by_name=True):
        owner_id: _User | None = Field(validation_alias='responsible')

    view = app.project(_Teams, into=_Alternate, via=(_Users,))
    root = view.explain().queries[-1]
    assert root.columns == ('owner_id',) and root.fields[0].source == 'owner_id'
    assert root.fields[0].inferred
    rows = asyncio.run(view.fetch(view.provider(), _Teams()))
    assert [row.owner_id for row in rows] == [_User(id=10), None]
    assert calls == [{10}]


def test_zero_and_multiple_matches_are_errors_even_on_nullable_fields(app):
    calls = _register(app)
    for via in [(), (_TeamUsers,), (_Restricted,)]:
        with pytest.raises(ResolveRegistrationError, match=r'_Card.owner.*owner_id.*UserId.*_User.*none'):
            app.project(_Teams, into=_Card, via=via)
    with pytest.raises(ResolveRegistrationError, match='_AdministrativeUsers, _Users'):
        app.project(_Teams, into=_Card, via=(_Users, _AdministrativeUsers))
    with pytest.raises(ResolveRegistrationError, match='EntityQuery'):
        app.project(_Teams, into=_Card, via=(_Teams,))
    assert calls == []
    assert app.project(_Teams, into=_Card, via=(_Users,)).explain().roots == (_Teams,)


def test_key_cardinality_and_different_newtype_declarations_cannot_be_guessed(app):
    _register(app)

    class WrongShape(BaseModel):
        reviewers: _User

    class WrongId(BaseModel):
        owner: _User = Field(validation_alias='id')

    with pytest.raises(ResolveRegistrationError, match='collection'):
        app.project(_Teams, into=WrongShape, via=(_Users,))
    with pytest.raises(ResolveRegistrationError, match='TeamId.*_User'):
        app.project(_Teams, into=WrongId, via=(_Users,))


def test_explicit_links_override_discovery_without_mutating_the_registry(app):
    calls = _register(app)

    class Explicit(BaseModel):
        owner: Annotated[_User | None, Resolve(_Users)] = Field(validation_alias='owner_id')

    view = app.project(_Teams, into=Explicit, via=(_AdministrativeUsers, _Users))
    assert not view.explain().queries[-1].fields[0].inferred
    assert asyncio.run(view.fetch(view.provider(), _Teams()))[0].owner.id == 10
    assert calls == [{10}]
    assert app.query_annotations[_Teams].render_target is None

    class Later(_Users):
        pass

    with pytest.raises(QueryNotRegisteredError):
        app.project(_Teams, into=_Card, via=(Later,))

    @app.queries
    async def other(q: Later) -> dict[UserId, _User]:
        return {}

    assert app.project(_Teams, into=Explicit, via=(_Users, _AdministrativeUsers)) is view
    assert Later not in view.explain().roots


def test_semantic_discovery_requires_a_typed_id_and_a_typed_row(app):
    _register(app)

    class PlainRow(TypedDict):
        owner_id: int

    class Plain(Query[PlainRow]):
        pass

    class Untyped(Query[dict]):
        pass

    class Owner(BaseModel):
        owner: _User = Field(validation_alias='owner_id')

    @app.queries(Plain)
    def plain() -> PlainRow:
        return {'owner_id': 1}

    @app.queries(Untyped)
    def untyped() -> dict:
        return {'owner_id': 1}

    with pytest.raises(ResolveRegistrationError, match='NewType'):
        app.project(Plain, into=Owner, via=(_Users,))
    with pytest.raises(QueryRegistrationError, match='TypedDict'):
        app.project(Untyped, into=Owner, via=(_Users,))
