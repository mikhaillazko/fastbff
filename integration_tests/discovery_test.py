"""Semantic discovery is local to the selected view and its explicit candidate set."""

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


def test_summary_omits_unused_candidates(app):
    # Arrange
    _register(app)
    summary = app.project(_Teams, into=_Summary, via=(_AdministrativeUsers, _Users))

    # Act
    plan = summary.explain()

    # Assert
    assert [q.query_type for q in plan.queries] == [_Teams]


_CANDIDATES = (_TeamUsers, _Users, _Restricted)


def test_discovery_ignores_candidate_order_and_duplicates(app):
    # Arrange
    _register(app)
    view = app.project(_Teams, into=_Card, via=_CANDIDATES)

    # Act
    reordered = app.project(_Teams, into=_Card, via=(_Users, _Restricted, _TeamUsers, _Users))

    # Assert
    assert reordered is view


def test_plan_includes_only_selected_matches_and_marks_inferred_roles(app):
    # Arrange
    _register(app)
    view = app.project(_Teams, into=_Card, via=_CANDIDATES)

    # Act
    plan = view.explain()

    # Assert
    loader, root = plan.queries
    assert loader.query_type is _Users
    assert root.query_type is _Teams
    assert [(edge.source, edge.inferred) for edge in root.fields] == [('owner_id', True), ('reviewers', True)]
    assert '[inferred]' in str(plan)
    assert not _Card.model_fields['owner'].metadata


@pytest.fixture()
def card_route(app):
    calls = _register(app)
    view = app.project(_Teams, into=_Card, via=_CANDIDATES)
    api = FastAPI()

    @api.get('/')
    async def page(ex: Annotated[QueryExecutor, Depends(view.provider)]) -> list[_Card]:
        return await view.fetch(ex, _Teams())

    return api, calls


def test_card_route_omits_headers_from_unselected_loaders(card_route):
    # Arrange
    api, _ = card_route

    # Act
    operation = api.openapi()['paths']['/']['get']

    # Assert
    assert 'parameters' not in operation


def test_card_route_combines_roles_in_a_single_batch(card_route):
    # Arrange
    api, calls = card_route

    # Act
    with TestClient(api) as client:
        response = client.get('/')

    # Assert
    assert response.status_code == 200
    assert response.json() == [
        {'id': 1, 'owner': {'id': 10}, 'reviewers': [{'id': 20}, {'id': 10}, {'id': 20}]},
        {'id': 2, 'owner': None, 'reviewers': []},
    ]
    assert calls == [{10, 20, 99}]


def test_inferred_relation_cannot_overwrite_a_local_id_field(app):
    # Arrange
    calls = _register(app)

    class _Overlapping(BaseModel):
        owner_id: UserId | None
        owner: _User | None = Field(validation_alias='owner_id')

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        app.project(_Teams, into=_Overlapping, via=(_Users,))
    valid_plan = app.project(_Teams, into=_Card, via=(_Users,)).explain()

    # Assert
    exc_info.match(r'_Overlapping.owner_id.*_Overlapping.owner.*distinct')
    assert not calls
    assert valid_plan.roots == (_Teams,)


@pytest.mark.anyio
async def test_typed_name_fallback_matches_the_projection_and_plan(app):
    # Arrange
    calls = _register(app)

    class _Alternate(BaseModel, populate_by_name=True):
        owner_id: _User | None = Field(validation_alias='responsible')

    view = app.project(_Teams, into=_Alternate, via=(_Users,))
    executor = view.provider()

    # Act
    root = view.explain().queries[-1]
    rows = await view.fetch(executor, _Teams())

    # Assert
    assert root.columns == ('owner_id',)
    assert root.fields[0].source == 'owner_id'
    assert root.fields[0].inferred
    assert [row.owner_id for row in rows] == [_User(id=10), None]
    assert calls == [{10}]


@pytest.mark.parametrize(
    ('via', 'message'),
    [
        pytest.param((), r'_Card.owner.*owner_id.*UserId.*_User.*none', id='no-candidates'),
        pytest.param((_TeamUsers,), r'_Card.owner.*owner_id.*UserId.*_User.*none', id='wrong-id'),
        pytest.param((_Restricted,), r'_Card.owner.*owner_id.*UserId.*_User.*none', id='requires-tenant'),
        pytest.param((_Users, _AdministrativeUsers), '_AdministrativeUsers, _Users', id='ambiguous'),
        pytest.param((_Teams,), 'EntityQuery', id='not-an-entity'),
    ],
)
def test_invalid_candidates_are_rejected_even_on_nullable_fields(app, via, message):
    # Arrange
    calls = _register(app)

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        app.project(_Teams, into=_Card, via=via)
    valid_plan = app.project(_Teams, into=_Card, via=(_Users,)).explain()

    # Assert
    exc_info.match(message)
    assert calls == []
    assert valid_plan.roots == (_Teams,)


def test_discovery_rejects_mismatched_collection_cardinality(app):
    # Arrange
    _register(app)

    class WrongShape(BaseModel):
        reviewers: _User

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        app.project(_Teams, into=WrongShape, via=(_Users,))

    # Assert
    exc_info.match('collection')


def test_discovery_distinguishes_newtype_declarations(app):
    # Arrange
    _register(app)

    class WrongId(BaseModel):
        owner: _User = Field(validation_alias='id')

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        app.project(_Teams, into=WrongId, via=(_Users,))

    # Assert
    exc_info.match('TeamId.*_User')


class _Explicit(BaseModel):
    owner: Annotated[_User | None, Resolve(_Users)] = Field(validation_alias='owner_id')


@pytest.mark.anyio
async def test_explicit_links_override_discovery_without_mutating_the_registry(app):
    # Arrange
    calls = _register(app)
    view = app.project(_Teams, into=_Explicit, via=(_AdministrativeUsers, _Users))
    executor = view.provider()

    # Act
    plan = view.explain()
    rows = await view.fetch(executor, _Teams())

    # Assert
    assert not plan.queries[-1].fields[0].inferred
    assert rows[0].owner.id == 10
    assert calls == [{10}]
    assert app.query_annotations[_Teams].render_target is None


def test_later_candidate_registration_preserves_existing_projection(app):
    # Arrange
    _register(app)
    view = app.project(_Teams, into=_Explicit, via=(_AdministrativeUsers, _Users))

    class Later(_Users):
        pass

    with pytest.raises(QueryNotRegisteredError):
        app.project(_Teams, into=_Card, via=(Later,))

    # Act
    @app.queries
    async def other(q: Later) -> dict[UserId, _User]:
        return {}

    current = app.project(_Teams, into=_Explicit, via=(_Users, _AdministrativeUsers))
    plan = view.explain()

    # Assert
    assert current is view
    assert Later not in plan.roots


class _Owner(BaseModel):
    owner: _User = Field(validation_alias='owner_id')


def test_semantic_discovery_requires_a_typed_id(app):
    # Arrange
    _register(app)

    class PlainRow(TypedDict):
        owner_id: int

    class Plain(Query[PlainRow]):
        pass

    @app.queries(Plain)
    def plain() -> PlainRow:
        return {'owner_id': 1}

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        app.project(Plain, into=_Owner, via=(_Users,))

    # Assert
    exc_info.match('NewType')


def test_semantic_discovery_requires_a_typed_row(app):
    # Arrange
    _register(app)

    class Untyped(Query[dict]):
        pass

    @app.queries(Untyped)
    def untyped() -> dict:
        return {'owner_id': 1}

    # Act
    with pytest.raises(QueryRegistrationError) as exc_info:
        app.project(Untyped, into=_Owner, via=(_Users,))

    # Assert
    exc_info.match('TypedDict')
