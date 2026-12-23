"""Use declared source types at compilation, before validation erases NewType IDs."""

from collections.abc import Iterable
from collections.abc import Mapping
from typing import Any
from typing import NewType
from typing import get_args
from typing import get_origin
from typing import get_type_hints
from typing import is_typeddict

from fastbff.composition.plan import NestedField
from fastbff.composition.plan import RenderPlan
from fastbff.composition.plan import _unwrap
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


def validate_keys(render: RenderPlan, raw_type: Any, queries: Mapping[type, QueryAnnotation]) -> None:
    """Check each DTO and raw row pair once, including recursive mappings."""
    row = _unwrap(raw_type)
    if render.kind in ('list', 'mapping'):
        args = get_args(row)
        if not args:
            return
        row = _unwrap(args[-1])

    todo = [(render.root, row)]
    seen = set()
    while todo:
        model, row = todo.pop()
        if not isinstance(row, type) or (model, row) in seen:
            continue
        seen.add((model, row))
        columns = typed_columns(row)
        for field in render.fields[model]:
            key = field.key(columns)
            if key not in columns:
                continue
            column = columns[key]
            source = element_type(column) if field.is_collection else _unwrap(column)
            if isinstance(field, NestedField):
                todo.append((field.model, source))
                continue
            target = field.resolve.query_type
            if target is None or not isinstance(source, NewType):
                continue
            expected = _unwrap(queries[target].entity_key_type)
            if isinstance(expected, NewType) and source is not expected:
                raise ResolveRegistrationError(
                    f'{model.__name__}.{field.name} reads {row.__name__}.{key} ({source.__name__}), '
                    f'but {target.__name__} requires {expected.__name__}.'
                )
