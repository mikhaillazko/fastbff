"""A typed handle for a route-specific view of an existing row handler."""

from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import replace
from typing import TYPE_CHECKING
from typing import Any
from typing import get_args
from typing import get_origin

from pydantic import BaseModel
from pydantic import RootModel
from pydantic import TypeAdapter

from fastbff.composition.plan import _unwrap
from fastbff.composition.plan import classify_render
from fastbff.composition.plan import prepare_model
from fastbff.composition.plan import projection_key
from fastbff.composition.projection import View
from fastbff.core.definitions import QueryAnnotation
from fastbff.core.definitions import _without_metadata
from fastbff.core.inspection import QueryPlan
from fastbff.core.inspection import describe_plan
from fastbff.core.query import Query
from fastbff.core.semantics import infer_links
from fastbff.core.semantics import typed_columns
from fastbff.exceptions import QueryRegistrationError
from fastbff.execution.executor import QueryExecutor
from fastbff.execution.executor import SyncQueryExecutor

if TYPE_CHECKING:
    from fastbff.integrations.fastapi import Providers


@dataclass(frozen=True, slots=True, eq=False)
class Projection[Source: Query, Result]:
    """Use Depends(view.provider) and await view.fetch(executor, query)."""

    source: type[Source]
    _view: View
    _providers: 'Providers'
    _roots: frozenset[type]

    @property
    def _output_adapter(self) -> TypeAdapter[Result]:
        """Stubs share the compiled result contract, including its exact shape."""
        return self._providers.plan.queries[self.source].output_adapter

    @property
    def provider(self) -> Callable[..., QueryExecutor]:
        return self._providers.provide

    @property
    def sync_provider(self) -> Callable[..., SyncQueryExecutor]:
        return self._providers.provide_sync

    def explain(self) -> QueryPlan:
        return describe_plan(self._providers.plan, self._roots)

    async def fetch(self, executor: QueryExecutor, query: Source) -> Result:
        """Fetch and validate the selected view with its own request executor."""
        return await executor._execute(query, self._view)

    def fetch_sync(self, executor: SyncQueryExecutor, query: Source) -> Result:
        """Fetch this view from a synchronous FastAPI route."""
        return executor._execute(query, self._view)


def project_entry(
    entry: QueryAnnotation, into: type[BaseModel], candidates: tuple[QueryAnnotation, ...]
) -> QueryAnnotation:
    """Build a new declaration. Never modify a shared handler or DTO."""
    if not isinstance(into, type) or not issubclass(into, BaseModel) or issubclass(into, RootModel):
        raise QueryRegistrationError('A projection requires a Pydantic object model as its target.')
    source = _unwrap(entry.return_type)
    many = get_origin(source) is list
    row = get_args(source)[0] if many else source
    origin = get_origin(row) or row
    if entry.entity or not isinstance(origin, type) or not issubclass(origin, Mapping):
        raise QueryRegistrationError(
            f'{entry.query_type.__name__} must have a handler returning a raw mapping row or list of mapping rows.'
        )
    columns = typed_columns(row)
    if candidates and not columns:
        raise QueryRegistrationError('Relation discovery via loaders requires a TypedDict with declared columns.')
    output: Any = list[into] if many else into
    if type(None) in get_args(_without_metadata(entry.output_type)):
        output = output | None
    prepare_model(into)
    inferred = infer_links(into, columns, candidates)
    render = classify_render(output, inferred=inferred)
    selected = []
    derived = {step.target.name: step for step in render.derivations.get(into, ())} if render else {}
    inherited = render.inherited[into] if render else {}
    inherited_names = {item.name for item in inherited.values()}
    for name, info in into.model_fields.items():
        if name in inherited_names:
            continue
        if name in derived:
            for arg in derived[name].arguments:
                if arg.sibling is None and arg.name not in inherited and (not columns or arg.name in columns):
                    selected.append(arg.name)
            continue
        key = projection_key(into, name, columns)
        if not isinstance(key, str):
            raise QueryRegistrationError(f'{into.__name__}.{name} requires a string validation alias.')
        if key in inherited:
            continue
        if columns and key not in columns:
            if info.is_required():
                raise QueryRegistrationError(
                    f'{into.__name__}.{name} requires missing column {key!r} in {row.__name__}.'
                )
            # A DTO default does not require the database to have that column.
            continue
        selected.append(key)
    view = View(into, tuple(dict.fromkeys(selected)), many, render)
    return replace(entry, output_type=output, view=view)
