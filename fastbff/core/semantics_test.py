from typing import Annotated
from typing import NewType
from typing import NotRequired
from typing import TypedDict

import pytest
from pydantic import BaseModel
from pydantic import Field
from typing_extensions import TypedDict as ExtensionsTypedDict

from fastbff import EntityQuery
from fastbff import Query
from fastbff import Resolve
from fastbff import ResolveRegistrationError

UserId = NewType('UserId', int)
TeamId = NewType('TeamId', int)


class _Users(EntityQuery[UserId, str]):
    ids: frozenset[UserId]


class _View(BaseModel):
    owner: Annotated[str | None, Resolve(_Users)] = Field(validation_alias='owner_id')


class _Good(TypedDict):
    owner_id: UserId | None


class _Bad(ExtensionsTypedDict):
    owner_id: NotRequired[Annotated[TeamId, 'belongs to a team']]


class _Untyped(TypedDict):
    owner_id: int


def _register(app):
    @app.queries
    async def users(q: _Users) -> dict[UserId, str]:
        return {key: f'user {key}' for key in q.ids}


@pytest.mark.parametrize('row_type', [_Good, _Untyped, dict])
@pytest.mark.anyio
async def test_compatible_rows_keep_existing_key_validation(app, row_type):
    # Arrange
    _register(app)

    class Read(Query[list[_View]]):
        pass

    @app.queries(Read)
    async def read() -> list[row_type]:
        return [{'owner_id': 3}, {'owner_id': '3'}, {'owner_id': None}]

    executor = app.executor_for(Read)()

    # Act
    result = await executor.fetch(Read())

    # Assert
    assert [item.owner for item in result] == ['user 3', 'user 3', None]


@pytest.mark.parametrize('operation', ['finalize', 'explain', 'executor_for'])
def test_mismatched_alias_fails_without_executing_a_handler(app, operation):
    # Arrange
    _register(app)

    class BadRead(Query[dict[str, _View]]):
        pass

    @app.queries(BadRead)
    def read() -> dict[str, _Bad]:
        raise AssertionError

    build = {
        'finalize': app.finalize,
        'explain': lambda: app.explain(BadRead),
        'executor_for': lambda: app.executor_for(BadRead),
    }[operation]

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        build()
    users_plan = app.explain(_Users)

    # Assert
    exc_info.match(r'_View.owner.*_Bad.owner_id.*TeamId.*_Users.*UserId')
    assert users_plan.roots == (_Users,)
    assert app.dependency_overrides == {}


def test_check_same_model_again_for_a_different_raw_shape(app):
    # Arrange
    _register(app)

    class Raw(TypedDict):
        first: _Good
        others: list[_Bad] | None

    class Group(BaseModel):
        others: list[_View] | None
        first: _View

    class Read(Query[Group | None]):
        pass

    @app.queries(Read)
    def read() -> Raw | None:
        raise AssertionError

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        app.finalize()

    # Assert
    exc_info.match('owner_id')


class _Tree(BaseModel):
    members: Annotated[list[str], Resolve(_Users)]
    children: list['_Tree'] = Field(default_factory=list)


class _Branch(TypedDict):
    members: tuple[UserId | None, ...]
    children: list['_Branch']


@pytest.mark.anyio
async def test_recursive_typed_rows_resolve_collection_items(app):
    # Arrange
    _register(app)

    class TreeQuery(Query[_Tree]):
        pass

    @app.queries(TreeQuery)
    async def tree() -> _Branch:
        return {'members': (1, None), 'children': [{'members': (2, 1), 'children': []}]}

    executor = app.executor_for(TreeQuery)()

    # Act
    root = await executor.fetch(TreeQuery())

    # Assert
    assert root.members == ['user 1']
    assert root.children[0].members == ['user 2', 'user 1']


def test_mismatched_collection_item_type_fails_at_finalize(app):
    # Arrange
    _register(app)

    class Wrong(TypedDict):
        members: list[TeamId | None]

    class BadTree(Query[_Tree]):
        pass

    @app.queries(BadTree)
    def bad_tree() -> Wrong:
        raise AssertionError

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        app.finalize()

    # Assert
    exc_info.match(r'_Tree.members.*TeamId.*UserId')
