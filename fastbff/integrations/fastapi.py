"""Translate FastAPI declarations into immutable executor bindings.

Every dependency occurrence gets a distinct signature slot. FastAPI owns
caching, scope handling, overrides and teardown, including across providers.
"""

from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from inspect import Parameter
from inspect import Signature
from inspect import signature
from typing import Annotated
from typing import Any
from typing import cast
from typing import get_args
from typing import get_origin

from fastapi import Depends
from fastapi.params import Depends as DependsParam

from fastbff.core.compiler import ExecutionPlan
from fastbff.core.compiler import compile_plan
from fastbff.core.definitions import QueryAnnotation
from fastbff.core.reflection import callable_hints
from fastbff.events import Observer
from fastbff.execution.executor import QueryExecutor
from fastbff.execution.executor import SyncQueryExecutor


def _bindings(func: Callable, parameters: list[Parameter], hints: dict[str, Any]) -> dict[str, str | None]:
    slots: dict[str, str | None] = {}
    for name, param in signature(func).parameters.items():
        annotation = hints.get(name, param.annotation)
        inner = annotation
        markers = []
        if get_origin(annotation) is Annotated:
            inner, *metadata = get_args(annotation)
            markers = [m for m in metadata if isinstance(m, DependsParam)]
        default = Parameter.empty
        if isinstance(param.default, DependsParam):
            default = param.default
            markers.append(default)
        if len(markers) > 1:
            raise TypeError(f'Multiple FastAPI dependency markers on {name}.')
        dependency = markers[0].dependency if markers else None
        if inner is SyncQueryExecutor or dependency is SyncQueryExecutor:
            raise TypeError('SyncQueryExecutor is for endpoints. Inject QueryExecutor into an async handler.')
        if inner is QueryExecutor or dependency is QueryExecutor:
            if dependency is not None and dependency is not QueryExecutor:
                raise TypeError(f'{name} cannot override executor self-injection.')
            slots[name] = None
        elif markers:
            slot = f'__dep_{len(parameters)}'
            slots[name] = slot
            parameters.append(Parameter(slot, Parameter.KEYWORD_ONLY, annotation=annotation, default=default))
    return slots


@dataclass(frozen=True, slots=True)
class Providers:
    plan: ExecutionPlan
    provide: Callable[..., QueryExecutor]
    provide_sync: Callable[..., SyncQueryExecutor]


def build_providers(
    annotations: Mapping[type, QueryAnnotation],
    *,
    hints_for: Callable[[Callable], dict[str, Any]] = callable_hints,
    parallel: bool = False,
    on_event: Observer | None = None,
) -> Providers:
    """Compile the selected query graph and expose its dependencies to FastAPI."""
    parameters: list[Parameter] = []
    plan = compile_plan(
        annotations, bindings_for=lambda f: _bindings(f, parameters, hints_for(f)), parallel=parallel, on_event=on_event
    )

    def provide_query_executor(**resolved: Any) -> QueryExecutor:
        return QueryExecutor.create(
            query_annotations=plan.queries,
            handler_index=plan.bindings,
            resolved_deps=resolved,
            parallel=plan.parallel,
            on_event=plan.on_event,
        )

    # PEP 362 exposes the generated keyword parameters to inspect.signature.
    cast(Any, provide_query_executor).__signature__ = Signature(parameters=parameters)
    provide_query_executor.__annotations__ = {p.name: p.annotation for p in parameters}
    return Providers(plan, provide_query_executor, build_sync_provider(provide_query_executor))


def build_provide_query_executor(
    annotations: Mapping[type, QueryAnnotation],
    *,
    hints_for: Callable[[Callable], dict[str, Any]] = callable_hints,
    parallel: bool = False,
    on_event: Observer | None = None,
) -> Callable[..., QueryExecutor]:
    """Compatibility entry point for callers that only need the async provider."""
    return build_providers(annotations, hints_for=hints_for, parallel=parallel, on_event=on_event).provide


def provide_sync_query_executor(inner: Annotated[QueryExecutor, Depends(QueryExecutor)]) -> SyncQueryExecutor:
    """Wrap the same request executor, including explicit host overrides."""
    return SyncQueryExecutor.create(inner)


def build_sync_provider(provider: Callable[..., QueryExecutor]) -> Callable[..., SyncQueryExecutor]:
    """Declare the selected provider directly so FastAPI can see its entire graph."""

    def provide(inner: Annotated[QueryExecutor, Depends(provider)]) -> SyncQueryExecutor:
        return SyncQueryExecutor.create(inner)

    return provide
