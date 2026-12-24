"""Plan response types once per definition, with no global model state."""

from typing import Annotated

import pytest
from pydantic import AliasChoices
from pydantic import AliasPath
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


@pytest.mark.anyio
async def test_recursive_plain_model_requires_no_rendering(app):
    # Arrange
    class Get(Query[Tree]):
        pass

    @app.queries(Get)
    async def get() -> dict:
        return {'children': [{}]}

    ex = app.finalize()()

    # Act
    result = await ex.fetch(Get())

    # Assert
    assert app.query_annotations[Get].render_target is None
    assert result == Tree(children=[Tree()])


@pytest.mark.anyio
async def test_back_edges_and_aliases_preserve_shared_rows_without_mutating_the_model(app):
    # Arrange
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

    executor = app.finalize()()

    # Act
    result = await executor.fetch(GetFolders())

    # Assert
    assert [row.owner for row in result] == ['1', '2']
    assert [row.children[0].parent.owner for row in result] == ['3', '3']
    assert result[0].children[0].parent.children == []
    assert seen == [{1, 2}, {3}]  # Resolve the current depth before its children.
    assert page[0]['owner_id'] == 1
    assert not any(name.startswith('__fastbff_') for model in [Folder, Child] for name in vars(model))


@pytest.mark.anyio
async def test_cyclic_input_is_distinct_from_a_recursive_schema(app):
    # Arrange
    @app.queries
    async def names(q: Names) -> dict[int, str]:
        return {n: str(n) for n in q.ids}

    @app.queries(GetFolders)
    async def folders() -> list[dict]:
        root = {'owner_id': 1}
        root['children'] = [{'parent': root}]
        return [root]

    executor = app.finalize()()

    # Act
    with pytest.raises(ResolveError) as exc_info:
        await executor.fetch(GetFolders())

    # Assert
    exc_info.match('Cyclic raw row')


def test_multiple_markers_fail_with_field_name():
    # Arrange
    class Bad(BaseModel):
        name: Annotated[str, Resolve(Names), Resolve(Names)]

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        classify_render(Bad)

    # Assert
    exc_info.match('Bad.name')


def test_distinct_resolvers_cannot_replace_the_same_validation_key(app):
    # Arrange
    async def public(keys):
        return dict.fromkeys(keys, 'display')

    async def internal(keys):
        return dict.fromkeys(keys, 'internal')

    class _Labels(BaseModel):
        label: Annotated[str, Resolve(resolver=public)] = Field(validation_alias='person_id')
        note: Annotated[str, Resolve(resolver=internal)] = Field(validation_alias='person_id')

    class _Read(Query[_Labels]):
        pass

    @app.queries(_Read)
    async def read() -> dict:
        raise AssertionError

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        app.executor_for(_Read)

    # Assert
    exc_info.match(r'_Labels.label.*_Labels.note.*person_id')


def test_nested_relation_and_local_field_cannot_share_a_column():
    # Arrange
    class _Group(BaseModel):
        child: Folder = Field(validation_alias='record')
        record: dict

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        classify_render(_Group)

    # Assert
    exc_info.match(r'_Group.child.*_Group.record')


def test_alias_choices_must_not_consume_a_replaced_relation_key():
    # Arrange
    class _Labels(BaseModel):
        primary: Annotated[str, Resolve(Names)] = Field(validation_alias='id')
        secondary: int = Field(validation_alias=AliasChoices('other', AliasPath('id', 'value')))

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        classify_render(_Labels)

    # Assert
    exc_info.match(r'_Labels.primary.*_Labels.secondary')


def test_relation_requires_a_single_string_alias():
    # Arrange
    class _Ambiguous(BaseModel):
        primary: Annotated[str, Resolve(Names)] = Field(validation_alias=AliasChoices('id', 'other'))

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        classify_render(_Ambiguous)

    # Assert
    exc_info.match(r'_Ambiguous.primary.*string')


@pytest.mark.anyio
async def test_missing_alias_does_not_read_another_fields_input(app):
    # Arrange
    class _Labels(BaseModel):
        primary: int = Field(validation_alias='label')
        label: Annotated[str | None, Resolve(Names)] = Field(validation_alias='label_id')

    class _Read(Query[_Labels]):
        pass

    @app.queries
    async def names(q: Names) -> dict[int, str]:
        raise AssertionError('The label_id input is absent.')

    @app.queries(_Read)
    async def read() -> dict:
        return {'label': 42}

    executor = app.executor_for(_Read)()

    # Act
    result = await executor.fetch(_Read())

    # Assert
    assert result.primary == 42
    assert result.label is None


@pytest.mark.anyio
async def test_populate_by_name_preserves_an_unambiguous_name_fallback(app):
    # Arrange
    class _Labels(BaseModel, populate_by_name=True):
        label: Annotated[str, Resolve(Names)] = Field(validation_alias='label_id')

    class _Read(Query[list[_Labels]]):
        pass

    @app.queries
    async def names(q: Names) -> dict[int, str]:
        return {key: str(key) for key in q.ids}

    @app.queries(_Read)
    async def read() -> list[dict]:
        return [{'label': 42}, {'label': 43, 'label_id': 44}]

    executor = app.executor_for(_Read)()

    # Act
    result = await executor.fetch(_Read())

    # Assert
    assert [row.label for row in result] == ['42', '44']


@pytest.mark.anyio
async def test_two_local_fields_may_still_read_one_key_beside_a_relation(app):
    # Arrange
    class _Labels(BaseModel):
        first: int = Field(validation_alias='id')
        second: int = Field(validation_alias='id')
        label: Annotated[str, Resolve(Names)] = Field(validation_alias='label_id')

    class _Read(Query[_Labels]):
        pass

    @app.queries
    async def names(q: Names) -> dict[int, str]:
        return {key: str(key) for key in q.ids}

    @app.queries(_Read)
    async def read() -> dict:
        return {'id': 42, 'label_id': 7}

    executor = app.executor_for(_Read)()

    # Act
    result = await executor.fetch(_Read())

    # Assert
    assert result.model_dump() == {'first': 42, 'second': 42, 'label': '7'}


def test_missing_forward_reference_reports_the_model():
    # Arrange
    class Incomplete(BaseModel):
        value: 'UnknownTarget'  # noqa: F821 - deliberately unresolved

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        classify_render(Incomplete)

    # Assert
    exc_info.match('Incomplete')
