"""Compile a finite model graph, including cycles, from Pydantic's public fields."""

from collections import defaultdict
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from types import MappingProxyType
from types import UnionType
from typing import Annotated
from typing import Any
from typing import ForwardRef
from typing import Union
from typing import get_args
from typing import get_origin
from typing import get_type_hints

from pydantic import BaseModel
from pydantic import PydanticUndefinedAnnotation

from fastbff.core.query import EntityQuery
from fastbff.exceptions import ResolveRegistrationError

type Model = type[BaseModel]


@dataclass(frozen=True, slots=True, eq=False)
class Resolve:
    """Attach a batch query or a batch-first resolver to a Pydantic field.

    Use ``Resolve(FetchUsers)`` for a registered EntityQuery or
    ``Resolve(resolver=fn)`` for a callable accepting ids followed by its
    dependencies. Pydantic treats this as inert metadata.
    """

    query_type: type | None = None
    resolver: Callable[..., Any] | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if (self.query_type is None) == (self.resolver is None):
            raise ResolveRegistrationError('Resolve(...) takes exactly one of a query type or resolver=<fn>.')
        if self.resolver is not None and not callable(self.resolver):
            raise ResolveRegistrationError('Resolve(resolver=...) requires a callable.')
        if self.query_type is not None and not isinstance(self.query_type, type):
            raise ResolveRegistrationError('Resolve(QueryType) requires a query class.')

    def __repr__(self) -> str:
        if self.resolver is not None:
            return f'Resolve(resolver={getattr(self.resolver, "__name__", repr(self.resolver))})'
        return f'Resolve({getattr(self.query_type, "__name__", self.query_type)})'


@dataclass(frozen=True, slots=True)
class FieldPlan:
    name: str
    alias: str | None
    is_collection: bool
    has_default: bool

    def key(self, row: Mapping[str, Any]) -> str:
        return self.alias if self.alias is not None and self.alias in row else self.name


@dataclass(frozen=True, slots=True)
class ResolveField(FieldPlan):
    resolve: Resolve
    inferred: bool = False


@dataclass(frozen=True, slots=True)
class NestedField(FieldPlan):
    model: Model


type FieldGroup = NestedField | tuple[ResolveField, ...]


def _can_batch(query: type) -> bool:
    if not issubclass(query, EntityQuery) or not query.batch_fields or len(query.model_fields) != 1:
        return False
    # A union can exceed a maximum or hide an individual field's shortfall.
    (ids,) = query.model_fields.values()
    return not any(hasattr(m, 'min_length') or hasattr(m, 'max_length') for m in ids.metadata)


def _field_groups(fields: tuple[ResolveField | NestedField, ...]) -> tuple[FieldGroup, ...]:
    """Only ID-only queries can share a batch without evaluating extra defaults."""
    groups: list[NestedField | list[ResolveField]] = []
    by_query: dict[type, list[ResolveField]] = {}
    for item in fields:
        if isinstance(item, NestedField):
            groups.append(item)
            continue
        query = item.resolve.query_type
        if query is not None and _can_batch(query):
            if query not in by_query:
                by_query[query] = []
                groups.append(by_query[query])
            by_query[query].append(item)
        else:
            groups.append([item])
    return tuple(tuple(group) if isinstance(group, list) else group for group in groups)


@dataclass(frozen=True, slots=True)
class RenderPlan:
    kind: str
    root: Model
    fields: Mapping[Model, tuple[ResolveField | NestedField, ...]]
    groups: Mapping[Model, tuple[FieldGroup, ...]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        groups = {model: _field_groups(items) for model, items in self.fields.items()}
        object.__setattr__(self, 'groups', MappingProxyType(groups))

    def resolves(self) -> Iterator[Resolve]:
        for fields in self.fields.values():
            for item in fields:
                if isinstance(item, ResolveField):
                    yield item.resolve


def _unwrap(t: Any) -> Any:
    """Strip Annotated and single-member optional wrappers in either order."""
    while True:
        if get_origin(t) is Annotated:
            t = get_args(t)[0]
        elif get_origin(t) in (Union, UnionType) and type(None) in get_args(t) and len(get_args(t)) == 2:
            t = next(a for a in get_args(t) if a is not type(None))
        else:
            return t


def _field_target(annotation: Any) -> tuple[bool, Any]:
    core = _unwrap(annotation)
    if get_origin(core) in (list, tuple, set, frozenset, Sequence):
        args = get_args(core)
        return True, _unwrap(args[0]) if args else Any
    return False, core


def prepare_model(model: Model) -> None:
    try:
        # A no-op for complete models. Forward references may have been
        # defined between decorator execution and finalization.
        model.model_rebuild()
    except PydanticUndefinedAnnotation as exc:
        raise ResolveRegistrationError(f'Cannot resolve fields of {model.__name__}. {exc}') from exc


def _inspect_fields(model: Model, inferred: Mapping[str, type] | None) -> Iterator[ResolveField | NestedField]:
    prepare_model(model)
    hints = None
    for name, info in model.model_fields.items():
        resolves = [marker for marker in info.metadata if isinstance(marker, Resolve)]
        if len(resolves) > 1:
            raise ResolveRegistrationError(f'{model.__name__}.{name} has multiple Resolve annotations.')
        collection, core = _field_target(info.annotation)
        # Older Pydantic 2 releases rebuild validation schemas but may leave
        # strings inside model_fields, e.g. list['Child']. Resolve only those.
        if isinstance(core, (str, ForwardRef)):
            try:
                if hints is None:
                    hints = get_type_hints(model, localns={model.__name__: model}, include_extras=True)
                collection, core = _field_target(hints[name])
            except (NameError, KeyError, TypeError) as exc:
                raise ResolveRegistrationError(f'Cannot resolve {model.__name__}.{name}. {exc}') from exc
        alias = info.validation_alias if isinstance(info.validation_alias, str) else None
        if resolves:
            yield ResolveField(name, alias, collection, not info.is_required(), resolves[0])
        elif inferred and name in inferred:
            yield ResolveField(name, alias, collection, not info.is_required(), Resolve(inferred[name]), inferred=True)
        elif isinstance(core, type) and issubclass(core, BaseModel):
            yield NestedField(name, alias, collection, not info.is_required(), core)


def model_shape(target: Any) -> tuple[str, Model] | None:
    """Find the top-level model in a supported single, list or mapping result."""
    target = _unwrap(target)
    kind = 'single'
    if get_origin(target) in (list, dict):
        kind = 'list' if get_origin(target) is list else 'mapping'
        args = get_args(target)
        if not args:
            return None
        target = _unwrap(args[-1])
    if not isinstance(target, type) or not issubclass(target, BaseModel):
        return None
    return kind, target


def classify_render(target: Any, *, inferred: Mapping[str, type] | None = None) -> RenderPlan | None:
    """Visit each model once, then retain paths leading to a Resolve field.

    Reverse reachability handles mutually recursive types even when the
    first back edge precedes the only relation in declaration order.
    """
    shape = model_shape(target)
    if shape is None:
        return None
    kind, target = shape

    graph: dict[Model, tuple[ResolveField | NestedField, ...]] = {}
    parents: dict[Model, set[Model]] = defaultdict(set)
    needed: set[Model] = set()
    todo: list[Model] = [target]
    while todo:
        model = todo.pop()
        if model in graph:
            continue
        graph[model] = tuple(_inspect_fields(model, inferred if model is target else None))
        for item in graph[model]:
            if isinstance(item, ResolveField):
                needed.add(model)
            else:
                parents[item.model].add(model)
                todo.append(item.model)

    if not needed:
        return None
    todo = list(needed)
    while todo:
        for parent in parents[todo.pop()] - needed:
            needed.add(parent)
            todo.append(parent)
    fields = {
        model: tuple(f for f in items if isinstance(f, ResolveField) or f.model in needed)
        for model, items in graph.items()
        if model in needed
    }
    return RenderPlan(kind, target, MappingProxyType(fields))
