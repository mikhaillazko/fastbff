"""Local calculations are independent of declaration order and request I/O."""

import json
from datetime import date
from typing import Annotated
from typing import TypedDict

import pytest
from pydantic import BaseModel
from pydantic import Field
from pydantic import ValidationError

from fastbff import Derive
from fastbff import EntityQuery
from fastbff import Query
from fastbff import Resolve
from fastbff import ResolveError
from fastbff import ResolveRegistrationError
from fastbff import SourceSelection
from fastbff.composition.plan import classify_render


class _Record(TypedDict):
    name: str
    issue_date: str
    secret: str


class _Read(Query[list[_Record]]):
    pass


@pytest.fixture()
def report(app):
    calls = []

    def issue_year(issue_date: date) -> int:
        calls.append(issue_date)
        return issue_date.year

    def describe(*, title: str, year: int, separator: str = ' ') -> str:
        return f'{title}{separator}{year}'

    def next_year(year: int) -> int:
        return year + 1

    class _Report(BaseModel, extra='allow'):
        label: Annotated[str, Derive(describe)] = Field(alias='display')
        next: Annotated[int, Derive(next_year)]
        year: Annotated[int, Derive(issue_year)] = Field(exclude=True)
        title: str = Field(validation_alias='name')

    selections = []

    @app.queries(_Read)
    async def records(selection: SourceSelection) -> list[_Record]:
        selections.append(selection)
        return [{'name': 'Start', 'issue_date': '2025-03-01', 'secret': 'private'}]

    return app.project(_Read, into=_Report), calls, selections


@pytest.mark.anyio
async def test_two_fields_reuse_one_validated_intermediate_and_hide_raw_inputs(report):
    # Arrange
    view, calls, selections = report

    # Act
    (item,) = await view.fetch(view.provider(), _Read())
    payload = item.model_dump(by_alias=True)

    # Assert
    assert payload == {'display': 'Start 2025', 'next': 2026, 'title': 'Start'}
    assert calls == [date(2025, 3, 1)]
    assert selections == [SourceSelection(('issue_date', 'name'), frozenset({'label', 'display', 'year', 'next'}))]


def test_explain_orders_calculations_and_distinguishes_raw_parameters(report):
    # Arrange
    view, calls, selections = report

    # Act
    plan = view.explain()
    steps = plan.queries[0].derivations
    metadata = json.dumps(plan.to_dict())

    # Assert
    assert [step.field for step in steps] == ['year', 'label', 'next']
    assert steps[1].parameters == ('title', 'year', 'separator')
    assert steps[1].raw_inputs == ('separator',)
    assert 'year <- issue_year(row.issue_date)' in str(plan)
    assert 'year' in metadata
    assert calls == selections == []


@pytest.mark.anyio
async def test_nested_derived_only_model_uses_local_fields_and_input_name_fallback(app):
    # Arrange
    def full_name(first: str, last: str) -> str:
        return f'{first} {last}'

    class _Person(BaseModel, populate_by_name=True, extra='forbid'):
        full: Annotated[str, Derive(full_name)]
        first: str = Field(validation_alias='given')
        last: str

    class _Entry(BaseModel):
        people: list[_Person]

    class _Entries(Query[dict[str, _Entry]]):
        pass

    @app.queries(_Entries)
    async def entries() -> dict[str, dict]:
        return {'group': {'people': [{'given': 'Lee', 'last': 'Li'}, {'first': 'Ana', 'last': 'Lo'}]}}

    # Act
    result = await app.executor_for(_Entries)().fetch(_Entries())

    # Assert
    assert [item.full for item in result['group'].people] == ['Lee Li', 'Ana Lo']


def test_cycle_including_a_later_field_is_rejected_at_compilation():
    # Arrange
    def first_value(second: int) -> int:
        return second

    def second_value(first: int) -> int:
        return first

    class _Cyclic(BaseModel):
        first: Annotated[int, Derive(first_value)]
        second: Annotated[int, Derive(second_value)]

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        classify_render(_Cyclic)

    # Assert
    exc_info.match(r'Cyclic.*_Cyclic.*first.*second.*first')


def test_self_reference_is_rejected():
    # Arrange
    def read_self(value: int) -> int:
        return value

    class _Self(BaseModel):
        value: Annotated[int, Derive(read_self)]

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        classify_render(_Self)

    # Assert
    exc_info.match('value -> value')


def test_mixed_markers_are_rejected():
    # Arrange
    class _Mixed(BaseModel):
        value: Annotated[int, Resolve(resolver=dict), Derive(lambda number: number)]

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        classify_render(_Mixed)

    # Assert
    exc_info.match('_Mixed.value')


@pytest.mark.parametrize('bad', [None, 42, str])
def test_derive_rejects_non_functions(bad):
    # Arrange
    expected = 'function'

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        Derive(bad)

    # Assert
    exc_info.match(expected)


async def _async_result(x: int) -> int:
    return x


def _generator(x: int):
    yield x


@pytest.mark.parametrize('bad', [_async_result, _generator, lambda *args: 1, lambda **kwargs: 1, lambda x, /: x])
def test_incompatible_functions_are_rejected_before_fetch(bad):
    # Arrange
    class _Invalid(BaseModel):
        value: Annotated[int, Derive(bad)]

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        classify_render(_Invalid)

    # Assert
    exc_info.match('_Invalid.value')


def test_missing_raw_parameter_in_a_typed_row_fails_without_calling_the_source(app):
    # Arrange
    def bad(missing_input: int) -> int:
        return missing_input

    class _Invalid(BaseModel):
        value: Annotated[int, Derive(bad)]

    @app.queries(_Read)
    async def records() -> list[_Record]:
        raise AssertionError

    # Act
    with pytest.raises(ResolveRegistrationError) as exc_info:
        app.project(_Read, into=_Invalid)

    # Assert
    exc_info.match('_Invalid.value.*missing_input.*_Record')


@pytest.mark.anyio
async def test_hidden_awaitable_is_closed_and_receives_field_context(app):
    # Arrange
    def wrapped(number: int):
        return _async_result(number)

    class _View(BaseModel):
        value: Annotated[int, Derive(wrapped)]

    class _Get(Query[_View]):
        pass

    @app.queries(_Get)
    async def get() -> dict:
        return {'number': 42}

    executor = app.executor_for(_Get)()

    # Act
    with pytest.raises(ResolveError, match='synchronous') as error:
        await executor.fetch(_Get())

    # Assert
    assert any('deriving _View.value' in note for note in error.value.__notes__)


@pytest.mark.anyio
async def test_invalid_input_is_retryable_and_the_successful_result_is_cached(app):
    # Arrange
    attempts = iter(['wrong', '3'])
    seen = []

    def double(number: int) -> int:
        seen.append(number)
        return number * 2

    class _View(BaseModel, extra='forbid'):
        value: Annotated[int, Derive(double)]

    class _Get(Query[_View]):
        pass

    @app.queries(_Get)
    async def get() -> dict:
        return {'number': next(attempts), 'value': 100}

    executor = app.executor_for(_Get)()

    # Act
    with pytest.raises(ValidationError) as error:
        await executor.fetch(_Get())
    result = await executor.fetch(_Get())
    cached = await executor.fetch(_Get())

    # Assert
    assert any('deriving _View.value' in note for note in error.value.__notes__)
    assert result is cached
    assert result.value == 6
    assert seen == [3]


@pytest.mark.anyio
@pytest.mark.parametrize('use_alias', [False, True])
async def test_raw_iterator_and_resolved_sibling_can_both_feed_a_calculation(app, use_alias):
    # Arrange
    class _Labels(EntityQuery[int, str]):
        ids: frozenset[int]

    @app.queries
    async def labels(q: _Labels) -> dict[int, str]:
        return {key: f'name-{key}' for key in q.ids if key != 1}

    def missing_count(ids: list[int], names: list[str]) -> int:
        return len(ids) - len(names)

    class _View(BaseModel, extra='forbid'):
        missing: Annotated[int, Derive(missing_count)]
        names: Annotated[list[str], Resolve(_Labels, source='ids')] = Field(
            validation_alias='ids' if use_alias else None
        )

    class _Get(Query[_View]):
        pass

    @app.queries(_Get)
    async def get() -> dict:
        return {'ids': iter([1, 2, 3])}

    # Act
    item = await app.executor_for(_Get)().fetch(_Get())

    # Assert
    assert item.missing == 1
    assert item.names == ['name-2', 'name-3']


@pytest.mark.anyio
async def test_final_field_constraints_apply_to_a_derived_value(app):
    # Arrange
    def difference(left: int, right: int) -> int:
        return left - right

    class _View(BaseModel):
        balance: Annotated[int, Derive(difference)] = Field(ge=0)

    class _Get(Query[_View]):
        pass

    @app.queries(_Get)
    async def get() -> dict:
        return {'left': 1, 'right': 2}

    executor = app.executor_for(_Get)()

    # Act
    with pytest.raises(ValidationError) as error:
        await executor.fetch(_Get())

    # Assert
    assert error.value.errors()[0]['loc'] == ('balance',)
