"""Use declared source types at compilation, before validation erases NewType IDs."""

from collections.abc import Iterable
from collections.abc import Mapping
from typing import Any
from typing import NewType
from typing import get_args
from typing import get_origin
from typing import get_type_hints
from typing import is_typeddict

from pydantic import BaseModel

from fastbff.composition.collect import Collect
from fastbff.composition.derive import Derive
from fastbff.composition.plan import Ancestor
from fastbff.composition.plan import AncestorField
from fastbff.composition.plan import NestedField
from fastbff.composition.plan import RenderPlan
from fastbff.composition.plan import Resolve
from fastbff.composition.plan import ResolveField
from fastbff.composition.plan import _field_target
from fastbff.composition.plan import _unwrap
from fastbff.composition.plan import projection_key
from fastbff.core.definitions import QueryAnnotation
from fastbff.exceptions import ResolveRegistrationError


def typed_columns(row_type: Any) -> dict[str, Any]:
    """Include inherited columns and strip Required, NotRequired and Annotated."""
    row_type = _unwrap(row_type)
    if not is_typeddict(row_type) and not (
        # typing_extensions.TypedDict on Python versions where is_typeddict
        # recognizes only the standard library metaclass.
        isinstance(row_type, type) and issubclass(row_type, dict) and hasattr(row_type, '__required_keys__')
    ):
        return {}
    try:
        return get_type_hints(row_type, localns={row_type.__name__: row_type})
    except (NameError, TypeError) as exc:
        raise ResolveRegistrationError(f'Cannot resolve columns of {row_type.__name__}. {exc}') from exc


def element_type(annotation: Any) -> Any:
    """Return a known homogeneous element type, or Any for untyped collections."""
    core = _unwrap(annotation)
    origin, args = get_origin(core), get_args(core)
    if not (isinstance(origin, type) and issubclass(origin, Iterable)) or issubclass(origin, Mapping):
        return Any
    if len(args) == 1 or (origin is tuple and len(args) == 2 and args[1] is ...):
        return _unwrap(args[0])
    return Any


def infer_links(
    model: type[BaseModel], columns: Mapping[str, Any], candidates: tuple[QueryAnnotation, ...]
) -> dict[str, type]:
    """Resolve a single typed link from a declared column to a field.

    Only the explicitly supplied operations participate. Never infer a
    column from an ID type, since several roles can share that type.
    """
    available = []
    for candidate in candidates:
        if candidate.entity is None:
            raise ResolveRegistrationError(f'{candidate.query_type.__name__} in via must be an EntityQuery.')
        if not candidate.required_entity_inputs:
            available.append(candidate)

    links: dict[str, type] = {}
    for name, info in model.model_fields.items():
        if any(isinstance(marker, (Resolve, Derive, Ancestor, Collect)) for marker in info.metadata):
            continue
        key = projection_key(model, name, columns)
        if not isinstance(key, str) or key not in columns:
            continue
        many, target = _field_target(info.annotation)
        column = columns[key]
        label = f'{model.__name__}.{name} from {key!r}'
        if many and isinstance(_unwrap(column), NewType):
            # One semantic ID can address a complete list, e.g. a household.
            many, target = False, _unwrap(info.annotation)
        if not many and isinstance(element_type(column), NewType):
            raise ResolveRegistrationError(f'{label} must agree on a single key or a collection of keys.')
        source = element_type(column) if many else _unwrap(column)
        if source is target or target is Any:
            continue
        if not isinstance(source, NewType):
            if (
                candidates
                and isinstance(target, type)
                and issubclass(target, BaseModel)
                and source in (int, str, bytes, float, bool)
            ):
                raise ResolveRegistrationError(f'{label} needs a NewType ID for discovery or an explicit Resolve.')
            continue
        # A local scalar may expose the semantic ID using its underlying type.
        if target is source.__supertype__:
            continue
        matches = [
            item.query_type
            for item in available
            if _unwrap(item.entity_key_type) is source and _unwrap(item.entity_value_type) == target
        ]
        if len(matches) != 1:
            found = ', '.join(sorted(query.__name__ for query in matches)) or 'none'
            target_name = getattr(target, '__name__', str(target))
            raise ResolveRegistrationError(
                f'{label} needs one loader for {source.__name__} -> {target_name}. '
                f'Matching loaders: {found}. Pass via=(Loader,) or declare Resolve explicitly. '
                'Use a resolver for additional required inputs.'
            )
        links[name] = matches[0]
    return links


def _validate_key(
    model: type[BaseModel], field: ResolveField, label: str, column: Any, queries: Mapping[type, QueryAnnotation]
) -> None:
    target = field.resolve.query_type
    if target is None:
        return
    expected = _unwrap(queries[target].entity_key_type)
    if not isinstance(expected, NewType):
        # A tuple of semantic IDs can itself be one composite key.
        return
    if (field.many_keys and isinstance(_unwrap(column), NewType)) or (
        not field.many_keys and isinstance(element_type(column), NewType)
    ):
        raise ResolveRegistrationError(
            f'{model.__name__}.{field.name} and {label} must agree on a single key or a collection of keys.'
        )
    source = element_type(column) if field.many_keys else _unwrap(column)
    if isinstance(source, NewType) and source is not expected:
        raise ResolveRegistrationError(
            f'{model.__name__}.{field.name} reads {label} ({source.__name__}), '
            f'but {target.__name__} requires {expected.__name__}.'
        )


def validate_keys(render: RenderPlan, raw_type: Any, queries: Mapping[type, QueryAnnotation]) -> None:
    """Check each DTO and raw row pair once, including recursive mappings."""
    for model, inherited in render.inherited.items():
        if not inherited:
            continue
        for field in render.fields[model]:
            if (
                isinstance(field, ResolveField)
                and field.resolve.source is not None
                and field.resolve.source in inherited
            ):
                item = inherited[field.resolve.source]
                _validate_key(
                    model, field, f'{model.__name__}.{item.name}', model.model_fields[item.name].annotation, queries
                )

    row = _unwrap(raw_type)
    if render.kind in ('list', 'mapping', 'mapping_list'):
        args = get_args(row)
        if not args:
            return
        row = _unwrap(args[-1])
        if render.kind == 'mapping_list':
            row = element_type(row)

    todo = [(render.root, row)]
    seen = set()
    while todo:
        model, row = todo.pop()
        if not isinstance(row, type) or (model, row) in seen:
            continue
        seen.add((model, row))
        columns = typed_columns(row)
        for step in render.derivations.get(model, ()):
            for arg in step.arguments:
                if (
                    arg.sibling is None
                    and arg.required
                    and columns
                    and arg.name not in columns
                    and arg.name not in render.inherited[model]
                ):
                    raise ResolveRegistrationError(
                        f'{model.__name__}.{step.target.name} requires missing column {arg.name!r} in {row.__name__}.'
                    )
        for field in render.fields[model]:
            if isinstance(field, AncestorField):
                continue
            key = field.source_key(columns)
            if key not in columns or key in render.inherited[model]:
                continue
            column = columns[key]
            if isinstance(field, NestedField):
                source = element_type(column) if field.is_collection else _unwrap(column)
                todo.append((field.model, source))
                continue
            _validate_key(model, field, f'{row.__name__}.{key}', column, queries)
