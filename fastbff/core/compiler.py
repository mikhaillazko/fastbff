"""Prepare and validate all declarations before publishing a provider."""

from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from inspect import isasyncgenfunction
from inspect import isgeneratorfunction
from inspect import signature
from types import MappingProxyType

from fastbff.core.definitions import QueryAnnotation
from fastbff.events import Observer
from fastbff.exceptions import QueryNotRegisteredError
from fastbff.exceptions import QueryRegistrationError
from fastbff.exceptions import ResolveRegistrationError

from .bindings import HandlerBindings
from .semantics import validate_keys


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    queries: Mapping[type, QueryAnnotation]
    bindings: HandlerBindings
    parallel: bool
    on_event: Observer | None


def select_queries(annotations: Mapping[type, QueryAnnotation], roots: frozenset[type]) -> dict[type, QueryAnnotation]:
    """Follow declared relation edges. Dynamic fetches must be explicit roots."""
    if not roots:
        raise QueryRegistrationError('executor_for requires at least one query class.')
    selected: set[type] = set()
    todo = list(roots)
    while todo:
        query = todo.pop()
        if query in selected:
            continue
        entry = annotations.get(query)
        if entry is None:
            raise QueryNotRegisteredError(f'No @queries registered for {query}. Register it before executor_for().')
        selected.add(query)
        render = entry.render_target
        if render is not None:
            for marker in render.resolves():
                if marker.query_type is not None:
                    _check_entity(marker.query_type, annotations)
                    todo.append(marker.query_type)
    # Keep FastAPI dependency ordering deterministic, regardless of root order.
    return {key: entry for key, entry in annotations.items() if key in selected}


def _check_entity(target: type, queries: Mapping[type, QueryAnnotation]) -> None:
    registered = queries.get(target)
    if registered is None or registered.entity is None:
        raise ResolveRegistrationError(
            f'Resolve({target.__name__}) targets a query that is not a registered EntityQuery. '
            'Register it before mounting.',
        )
    required = registered.required_entity_inputs
    if required:
        raise ResolveRegistrationError(
            f'Resolve({target.__name__}) cannot supply required fields {required}. '
            'Use Resolve(resolver=...) to provide them.',
        )


def compile_plan(
    annotations: Mapping[type, QueryAnnotation],
    *,
    bindings_for: Callable[[Callable], dict[str, str | None]],
    parallel: bool,
    on_event: Observer | None = None,
) -> ExecutionPlan:
    """Freeze handler slots and verify that the runtime calling convention binds."""
    queries = MappingProxyType(dict(annotations))
    bindings: dict[Callable, Mapping[str, str | None]] = {}
    resolvers: dict[Callable, None] = {}

    def prepare(func: Callable, *, handler: QueryAnnotation | None = None) -> None:
        resolver = handler is None
        name = getattr(func, '__name__', type(func).__name__)
        try:
            if any(isgeneratorfunction(f) or isasyncgenfunction(f) for f in (func, func.__call__)):
                raise TypeError('Expected a function returning a value, received a generator function.')
            if func not in bindings:
                bindings[func] = MappingProxyType(dict(bindings_for(func)))
            kwargs = dict.fromkeys(bindings[func])
            if handler is not None:
                for param, role in (
                    (handler.query_param_name, 'a query'),
                    (handler.selection_param_name, 'a SourceSelection'),
                ):
                    if param is None:
                        continue
                    if param in kwargs:
                        raise TypeError(f'{param} cannot be both {role} and a dependency.')
                    kwargs[param] = None
            args = (frozenset(),) if resolver else ()
            signature(func).bind(*args, **kwargs)
        except (NameError, TypeError, ValueError) as exc:
            error = ResolveRegistrationError if resolver else QueryRegistrationError
            raise error(f'Cannot invoke {name}. {exc}') from exc

    for entry in queries.values():
        render = entry.render_target
        _ = entry.output_adapter
        if entry.selection_param_name is not None:
            _ = entry.selection
        prepare(entry.original_func, handler=entry)
        if render is not None:
            for marker in render.resolves():
                if marker.resolver is not None:
                    resolvers[marker.resolver] = None
                elif marker.query_type is not None:
                    _check_entity(marker.query_type, queries)
            validate_keys(render, entry.return_type, queries)
    for resolver in resolvers:
        prepare(resolver)
    return ExecutionPlan(queries, MappingProxyType(bindings), parallel, on_event)
