"""Compile a finite model graph, including cycles, from Pydantic's public fields."""

from collections import defaultdict
from collections.abc import Callable
from collections.abc import Container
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
from typing import NewType
from typing import Union
from typing import get_args
from typing import get_origin
from typing import get_type_hints

from pydantic import AliasChoices
from pydantic import AliasPath
from pydantic import BaseModel
from pydantic import PydanticUndefinedAnnotation

from fastbff.composition.collect import Collect
from fastbff.composition.collect import CollectionPath
from fastbff.composition.collect import Segment
from fastbff.composition.derive import Argument
from fastbff.composition.derive import Derivation
from fastbff.composition.derive import Derive
from fastbff.composition.derive import order_derivations
from fastbff.composition.keys import FieldKey
from fastbff.composition.keys import Model
from fastbff.composition.keys import accepts_names
from fastbff.composition.keys import input_alias
from fastbff.core.query import EntityQuery
from fastbff.core.reflection import callable_hints
from fastbff.exceptions import ResolveRegistrationError


@dataclass(frozen=True, slots=True)
class Ancestor:
    """Read a declared field from the nearest enclosing row that defines it.

    The default source is the annotated field's name. Only values available
    before the child level starts can be inherited.
    """

    field: str | None = None

    def __post_init__(self) -> None:
        if self.field is not None and (not isinstance(self.field, str) or not self.field.isidentifier()):
            raise ResolveRegistrationError('Ancestor requires a field name.')


@dataclass(frozen=True, slots=True, eq=False)
class Resolve:
    """Attach a batch query or a batch-first resolver to a Pydantic field.

    Use ``Resolve(FetchUsers)`` for a registered EntityQuery or
    ``Resolve(resolver=fn)`` for a callable accepting ids followed by its
    dependencies. Set ``source='id'`` to read a raw column independently
    of the field's validation key. Pydantic treats this as inert metadata.
    """

    query_type: type | None = None
    resolver: Callable[..., Any] | None = field(default=None, kw_only=True)
    source: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if (self.query_type is None) == (self.resolver is None):
            raise ResolveRegistrationError('Resolve(...) takes exactly one of a query type or resolver=<fn>.')
        if self.resolver is not None and not callable(self.resolver):
            raise ResolveRegistrationError('Resolve(resolver=...) requires a callable.')
        if self.query_type is not None and not isinstance(self.query_type, type):
            raise ResolveRegistrationError('Resolve(QueryType) requires a query class.')
        if self.source is not None and (not isinstance(self.source, str) or not self.source):
            raise ResolveRegistrationError('Resolve source must be a nonempty column name.')

    def __repr__(self) -> str:
        source = f', source={self.source!r}' if self.source is not None else ''
        if self.resolver is not None:
            return f'Resolve(resolver={getattr(self.resolver, "__name__", repr(self.resolver))}{source})'
        return f'Resolve({getattr(self.query_type, "__name__", self.query_type)}{source})'


@dataclass(frozen=True, slots=True)
class FieldPlan(FieldKey):
    is_collection: bool
    has_default: bool

    def source_key(self, row: Container[str]) -> str:
        return self.key(row)


@dataclass(frozen=True, slots=True)
class ResolveField(FieldPlan):
    resolve: Resolve
    inferred: bool = False
    grouped: bool = field(default=False, kw_only=True)

    @property
    def many_keys(self) -> bool:
        return self.is_collection and not self.grouped

    def source_key(self, row: Container[str]) -> str:
        return self.resolve.source or self.key(row)


@dataclass(frozen=True, slots=True)
class NestedField(FieldPlan):
    model: Model


@dataclass(frozen=True, slots=True)
class AncestorField(FieldPlan):
    source: str


type PlannedField = ResolveField | NestedField | AncestorField
type FieldGroup = NestedField | tuple[ResolveField, ...]


def _can_batch(query: type) -> bool:
    if not issubclass(query, EntityQuery) or not query.batch_fields or len(query.model_fields) != 1:
        return False
    # A union can exceed a maximum or hide an individual field's shortfall.
    (ids,) = query.model_fields.values()
    return not any(hasattr(m, 'min_length') or hasattr(m, 'max_length') for m in ids.metadata)


def _field_groups(fields: tuple[PlannedField, ...], batchable: frozenset[type]) -> tuple[FieldGroup, ...]:
    """Only ID-only queries can share a batch without evaluating extra defaults."""
    groups: list[NestedField | list[ResolveField]] = []
    by_query: dict[type, list[ResolveField]] = {}
    for item in fields:
        if isinstance(item, AncestorField):
            continue
        if isinstance(item, NestedField):
            groups.append(item)
            continue
        query = item.resolve.query_type
        if query is not None and query in batchable:
            if query not in by_query:
                by_query[query] = []
                groups.append(by_query[query])
            by_query[query].append(item)
        else:
            groups.append([item])
    return tuple(tuple(group) if isinstance(group, list) else group for group in groups)


def projection_key(model: Model, name: str, columns: Container[str]) -> str | AliasChoices | AliasPath:
    """Read an explicit source first, then the validation alias or accepted name."""
    for marker in model.model_fields[name].metadata:
        if isinstance(marker, Resolve) and marker.source is not None:
            return marker.source
    alias = input_alias(model, name)
    if isinstance(alias, (AliasChoices, AliasPath)):
        return alias
    return FieldKey(name, alias, by_name=accepts_names(model)).key(columns)


def _check_sources(model: Model, fields: tuple[PlannedField, ...], steps: tuple[Derivation, ...]) -> frozenset[str]:
    """Enforce distinct write destinations and identify inputs private to the renderer."""
    transformed = {field.name for field in fields}
    inherited = {item.name for item in fields if isinstance(item, AncestorField)}
    transformed.update(step.target.name for step in steps)
    readers: dict[str, str] = {}
    by_name = accepts_names(model)
    for name in model.model_fields:
        alias = input_alias(model, name)
        if name in transformed and isinstance(alias, (AliasChoices, AliasPath)):
            raise ResolveRegistrationError(f'{model.__name__}.{name} requires a string validation alias.')
        keys = {name} if by_name or alias is None or name in inherited else set()
        for choice in alias.choices if isinstance(alias, AliasChoices) else (alias,):
            key = choice.path[0] if isinstance(choice, AliasPath) else choice
            if isinstance(key, str):
                keys.add(key)
        for key in keys:
            previous = readers.get(key)
            if previous is not None and (previous in transformed or name in transformed):
                raise ResolveRegistrationError(
                    f'{model.__name__}.{previous} and {model.__name__}.{name} share input {key!r}. '
                    'Use distinct validation keys and Resolve(..., source=...) to read a shared column.'
                )
            readers[key] = name
    sources = {
        item.resolve.source for item in fields if isinstance(item, ResolveField) and item.resolve.source is not None
    }
    sources.update(arg.name for step in steps for arg in step.arguments if arg.sibling is None)
    return frozenset(sources.difference(readers))


@dataclass(frozen=True, slots=True)
class RenderPlan:
    kind: str
    root: Model
    fields: Mapping[Model, tuple[PlannedField, ...]]
    derivations: Mapping[Model, tuple[Derivation, ...]] = field(default_factory=lambda: MappingProxyType({}))
    groups: Mapping[Model, tuple[FieldGroup, ...]] = field(init=False, repr=False)
    batchable: frozenset[type] = field(init=False, repr=False)
    inherited: Mapping[Model, Mapping[str, AncestorField]] = field(init=False, repr=False)
    ancestor_keys: Mapping[tuple[Model, str], FieldKey] = field(init=False, repr=False)
    private_inputs: Mapping[Model, frozenset[str]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        private = {
            model: _check_sources(model, items, self.derivations.get(model, ())) for model, items in self.fields.items()
        }
        object.__setattr__(self, 'private_inputs', MappingProxyType(private))
        queries = {resolve.query_type for resolve in self.resolves() if resolve.query_type is not None}
        batchable = frozenset(query for query in queries if _can_batch(query))
        object.__setattr__(self, 'batchable', batchable)
        groups = {model: _field_groups(items, batchable) for model, items in self.fields.items()}
        object.__setattr__(self, 'groups', MappingProxyType(groups))
        inherited = {
            model: MappingProxyType({item.key(()): item for item in items if isinstance(item, AncestorField)})
            for model, items in self.fields.items()
        }
        object.__setattr__(self, 'inherited', MappingProxyType(inherited))
        object.__setattr__(self, 'ancestor_keys', MappingProxyType(_ancestor_keys(self)))

    def resolves(self) -> Iterator[Resolve]:
        for fields in self.fields.values():
            for item in fields:
                if isinstance(item, ResolveField):
                    yield item.resolve


def _ancestor_keys(plan: RenderPlan) -> dict[tuple[Model, str], FieldKey]:
    """Prove availability on every path, stopping at the nearest declaration."""
    if not any(plan.inherited.values()):
        return {}
    parents: dict[Model, set[Model]] = defaultdict(set)
    pending = {(model, step.target.name) for model, steps in plan.derivations.items() for step in steps}
    for model, fields in plan.fields.items():
        for item in fields:
            if isinstance(item, NestedField):
                parents[item.model].add(model)
                pending.add((model, item.name))

    keys = {}
    for model, inherited in plan.inherited.items():
        for item in inherited.values():
            label = f'{model.__name__}.{item.name}'
            expected_depth, expected = _collection_shape(model.model_fields[item.name].annotation)
            todo = [model]
            seen = set()
            while todo:
                child = todo.pop()
                if child in seen:
                    continue
                seen.add(child)
                if child is plan.root and not item.has_default:
                    raise ResolveRegistrationError(
                        f'{label} needs an ancestor declaring {item.source!r} on every path from {plan.root.__name__}.'
                    )
                for parent in parents[child]:
                    if item.source not in parent.model_fields:
                        todo.append(parent)
                    elif (parent, item.source) in pending:
                        raise ResolveRegistrationError(
                            f'{label} cannot inherit {parent.__name__}.{item.source} before its children finish.'
                        )
                    else:
                        source = f'{parent.__name__}.{item.source}'
                        depth, actual = _collection_shape(parent.model_fields[item.source].annotation)
                        _check_semantic_ids(label, expected, source, actual)
                        if isinstance(expected, NewType) and expected is actual and depth != expected_depth:
                            raise ResolveRegistrationError(f'{label} and {source} must agree on ID collection depth.')
                        keys[parent, item.source] = FieldKey.bind(parent, item.source)
    return keys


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


def _grouped(marker: Resolve, item: Any) -> bool:
    """A list field consumes one key if each lookup already returns that list.

    Compare collection nesting rather than concrete DTOs. A callable may
    supply raw rows for validation, and list[list[T]] can select many groups.
    Untyped resolvers retain the original one-key-per-item convention.
    """
    if marker.resolver is not None:
        try:
            output = callable_hints(marker.resolver).get('return')
        except (NameError, TypeError) as exc:
            raise ResolveRegistrationError(f'Cannot resolve annotations of {marker}. {exc}') from exc
    else:
        output = getattr(marker.query_type, '__query_return_type__', None)
    output = _unwrap(output)
    origin, args = get_origin(output), get_args(output)
    if not isinstance(origin, type) or not issubclass(origin, Mapping) or len(args) != 2:
        return False
    value = args[1]
    while True:
        group, value = _field_target(value)
        if not group:
            return False
        nested, item = _field_target(item)
        if not nested:
            return True


def prepare_model(model: Model) -> None:
    try:
        # A no-op for complete models. Forward references may have been
        # defined between decorator execution and finalization.
        model.model_rebuild()
    except PydanticUndefinedAnnotation as exc:
        raise ResolveRegistrationError(f'Cannot resolve fields of {model.__name__}. {exc}') from exc


def _resolved_hint(model: Model, name: str, hints: dict[str, Any]) -> Any:
    # Older Pydantic 2 releases may keep strings inside model_fields, e.g.
    # list['Child'], even after rebuilding a complete validation schema.
    try:
        if not hints:
            hints.update(get_type_hints(model, localns={model.__name__: model}, include_extras=True))
        return hints[name]
    except (NameError, KeyError, TypeError) as exc:
        raise ResolveRegistrationError(f'Cannot resolve {model.__name__}.{name}. {exc}') from exc


def _collection_shape(annotation: Any) -> tuple[int, Any]:
    """Count collection layers and identify the innermost homogeneous type."""
    depth = 0
    annotation = _unwrap(annotation)
    while True:
        if get_origin(annotation) is tuple:
            args = get_args(annotation)
            if len(args) > 1 and args[-1] is not ... and any(arg != args[0] for arg in args[1:]):
                return depth + 1, Any  # A composite key does not have a single semantic type.
        many, annotation = _field_target(annotation)
        if not many:
            return depth, annotation
        depth += 1


def _check_semantic_ids(label: str, expected: Any, source: str, actual: Any) -> None:
    if isinstance(expected, NewType) and isinstance(actual, NewType) and expected is not actual:
        raise ResolveRegistrationError(
            f'{label} requires {expected.__name__}, but {source} declares {actual.__name__}.'
        )


def _compile_collection(model: Model, name: str, marker: Collect) -> Derivation:
    """Resolve Python field names once. The first field is also a local calculation dependency."""
    label = f'{model.__name__}.{name}'
    levels, expected = _collection_shape(model.model_fields[name].annotation)
    if not levels:
        raise ResolveRegistrationError(f'{label} needs a collection type for Collect({marker.path!r}).')
    current: Any = model
    segments = []
    for part in marker.path.split('.'):
        if not isinstance(current, type) or not issubclass(current, BaseModel):
            raise ResolveRegistrationError(f'{label} cannot traverse {marker.path!r} through a non-model value.')
        prepare_model(current)
        if part not in current.model_fields:
            raise ResolveRegistrationError(f'{label} cannot collect missing field {current.__name__}.{part}.')
        key = FieldKey.bind(current, part)
        depth, target = _collection_shape(current.model_fields[part].annotation)
        if isinstance(target, (str, ForwardRef)):
            depth, target = _collection_shape(_resolved_hint(current, part, {}))
        current = target
        segments.append(Segment(key, depth))
    _check_semantic_ids(label, expected, marker.path, current)
    path = CollectionPath(marker.path, tuple(segments))
    first = segments[0].key
    return Derivation(FieldKey.bind(model, name), 'collect', path, (Argument(first.name, first, False),))


def _inspect_fields(model: Model, inferred: Mapping[str, type] | None) -> Iterator[PlannedField | Derivation]:
    prepare_model(model)
    hints = {}
    by_name = accepts_names(model)
    for name, info in model.model_fields.items():
        markers = [m for m in info.metadata if isinstance(m, (Resolve, Derive, Ancestor, Collect))]
        if len(markers) > 1:
            raise ResolveRegistrationError(
                f'{model.__name__}.{name} requires a single Resolve, Derive, Ancestor or Collect annotation.'
            )
        marker = markers[0] if markers else None
        if isinstance(marker, Derive):
            yield Derivation.compile(model, name, marker)
            continue
        if isinstance(marker, Collect):
            yield _compile_collection(model, name, marker)
            continue
        collection, core = _field_target(info.annotation)
        if isinstance(core, (str, ForwardRef)):
            collection, core = _field_target(_resolved_hint(model, name, hints))
        source = input_alias(model, name)
        alias = source if isinstance(source, str) else None
        if marker is None and inferred and name in inferred:
            marker = Resolve(inferred[name])
        if isinstance(marker, Ancestor):
            yield AncestorField(name, alias, collection, not info.is_required(), marker.field or name, by_name=by_name)
        elif marker is not None:
            yield ResolveField(
                name,
                alias,
                collection,
                not info.is_required(),
                marker,
                inferred=not markers,
                grouped=collection and _grouped(marker, core),
                by_name=by_name,
            )
        elif isinstance(core, type) and issubclass(core, BaseModel):
            yield NestedField(name, alias, collection, not info.is_required(), core, by_name=by_name)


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
        if kind == 'mapping' and get_origin(target) is list and get_args(target):
            kind = 'mapping_list'
            target = _unwrap(get_args(target)[0])
    if not isinstance(target, type) or not issubclass(target, BaseModel):
        return None
    return kind, target


def classify_render(target: Any, *, inferred: Mapping[str, type] | None = None) -> RenderPlan | None:
    """Visit each model once, then retain paths leading to a composed field.

    Reverse reachability handles mutually recursive types even when the
    first back edge precedes the only relation in declaration order.
    """
    shape = model_shape(target)
    if shape is None:
        return None
    kind, target = shape

    graph: dict[Model, tuple[PlannedField, ...]] = {}
    derivations: dict[Model, tuple[Derivation, ...]] = {}
    parents: dict[Model, set[Model]] = defaultdict(set)
    needed: set[Model] = set()
    todo: list[Model] = [target]
    while todo:
        model = todo.pop()
        if model in graph:
            continue
        fields: list[PlannedField] = []
        steps: list[Derivation] = []
        for item in _inspect_fields(model, inferred if model is target else None):
            if isinstance(item, Derivation):
                steps.append(item)
                continue
            fields.append(item)
            if isinstance(item, NestedField):
                parents[item.model].add(model)
                todo.append(item.model)
            else:
                needed.add(model)
        graph[model] = tuple(fields)
        if steps:
            needed.add(model)
            derivations[model] = order_derivations(model, steps)

    if not needed:
        return None
    todo = list(needed)
    while todo:
        for parent in parents[todo.pop()] - needed:
            needed.add(parent)
            todo.append(parent)
    retained = {
        model: tuple(f for f in items if not isinstance(f, NestedField) or f.model in needed)
        for model, items in graph.items()
        if model in needed
    }
    return RenderPlan(kind, target, MappingProxyType(retained), MappingProxyType(derivations))
