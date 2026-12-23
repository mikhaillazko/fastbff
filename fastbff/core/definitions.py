import types as builtin_types
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set
from dataclasses import dataclass
from functools import cached_property
from typing import Annotated
from typing import Any
from typing import TypeGuard
from typing import TypeVar
from typing import Union
from typing import get_args
from typing import get_origin

from pydantic import BaseModel
from pydantic import PydanticSchemaGenerationError
from pydantic import TypeAdapter

from fastbff.composition.plan import RenderPlan
from fastbff.composition.plan import classify_render
from fastbff.composition.projection import SourceSelection
from fastbff.composition.projection import View
from fastbff.composition.projection import derived_fields
from fastbff.core.reflection import callable_hints
from fastbff.exceptions import QueryRegistrationError

from .query import EntityQuery
from .query import Query


def _strip_none(t: Any) -> Any:
    """Remove NoneType from a simple Optional/Union for stable cache key construction."""
    origin = get_origin(t)
    if origin is Union or isinstance(t, builtin_types.UnionType):
        non_none = [a for a in get_args(t) if a is not type(None)]
        if len(non_none) == 1:
            return non_none[0]
    return t


def _is_query_subclass(annotation: Any) -> TypeGuard[type[Query]]:
    """Check whether *annotation* is a concrete subclass of :class:`Query`."""
    try:
        return isinstance(annotation, type) and issubclass(annotation, Query) and annotation is not Query
    except TypeError:
        return False


def extract_query_return_type(query_cls: type) -> Any | None:
    """Extract ``T`` from ``Query[T]`` via ``__query_return_type__`` set at class definition time."""
    return getattr(query_cls, '__query_return_type__', None)


def _without_metadata(t: Any) -> Any:
    return get_args(t)[0] if get_origin(t) is Annotated else t


def _same_type(actual: Any, expected: Any) -> bool:
    """Compare handler hints without the query's nested validation constraints."""
    expected = _without_metadata(expected)
    if actual == expected:
        return True
    origin = get_origin(expected)
    args, required = get_args(actual), get_args(expected)
    if not required or len(args) != len(required):
        return False
    if origin in (Union, builtin_types.UnionType):
        return (
            get_origin(actual) in (Union, builtin_types.UnionType)
            and all(any(_same_type(a, b) for a in args) for b in required)
            and all(any(_same_type(a, b) for b in required) for a in args)
        )
    # Literal and other special forms carry values, which can compare equal
    # across unrelated types. Those forms require the exact match above.
    return (
        isinstance(origin, type)
        and get_origin(actual) is origin
        and all(_same_type(a, b) for a, b in zip(args, required, strict=True))
    )


def _can_supply_rows(actual: Any, expected: Any) -> bool:
    """Allow raw mappings only at a matching DTO position."""
    expected = _without_metadata(expected)
    if actual != _strip_none(actual) and expected == _strip_none(expected):
        return False
    actual, expected = _strip_none(actual), _without_metadata(_strip_none(expected))
    if get_origin(expected) in (list, dict):
        if get_origin(expected) != get_origin(actual):
            return False
        raw_args, output_args = get_args(actual), get_args(expected)
        return bool(
            raw_args
            and output_args
            and len(raw_args) == len(output_args)
            and (len(raw_args) == 1 or _same_type(raw_args[0], output_args[0]))
            and _can_supply_rows(raw_args[-1], output_args[-1])
        )
    row_type = get_origin(actual) or actual
    return (
        isinstance(expected, type)
        and issubclass(expected, BaseModel)
        and isinstance(row_type, type)
        and issubclass(row_type, Mapping)
    )


def _find_ids_field(query_cls: type[Query], key_type: Any) -> str:
    """Prefer a declared ids field and reject ambiguous or incompatible collections."""
    fields = query_cls.model_fields
    candidates = []
    for name in ['ids'] if 'ids' in fields else fields:
        annotation = fields[name].annotation
        args = get_args(annotation)
        origin = get_origin(annotation)
        if (
            origin is tuple
            and args == (key_type, ...)
            or origin in (list, set, frozenset, Set, Sequence, Iterable)
            and args == (key_type,)
        ):
            candidates.append(name)
    if len(candidates) != 1:
        raise QueryRegistrationError(
            f'EntityQuery {query_cls.__name__!r} must declare an ids field with elements of type {key_type}. '
            'Use ids: frozenset[K] or a single unambiguous collection of K.',
        )
    return candidates[0]


@dataclass(frozen=True, slots=True)
class EntityDefinition:
    ids_field: str
    input_name: str
    container: Callable
    key_adapter: TypeAdapter[Any]
    key_type: Any
    value_type: Any
    max_batch_size: int | None

    @classmethod
    def from_query(cls, query_type: type[EntityQuery], output: Any) -> 'EntityDefinition':
        if get_origin(output) is not dict:
            raise QueryRegistrationError(f'{query_type.__name__} must declare EntityQuery[K, V].')
        key, value = get_args(output)
        name = _find_ids_field(query_type, key)
        field = query_type.model_fields[name]
        origin = get_origin(field.annotation)
        container = origin if origin in (list, tuple, set) else tuple if origin in (Sequence, Iterable) else frozenset
        alias = field.validation_alias
        limit = query_type.max_batch_size
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise QueryRegistrationError(f'{query_type.__name__}.max_batch_size must be a positive integer or None.')
        if not isinstance(query_type.batch_fields, bool):
            raise QueryRegistrationError(f'{query_type.__name__}.batch_fields must be a boolean.')
        return cls(
            name, alias if isinstance(alias, str) else name, container, TypeAdapter(key), key, _strip_none(value), limit
        )


@dataclass(frozen=True, eq=False)
class QueryAnnotation:
    """Immutable query declaration with cached output and rendering metadata."""

    original_func: Callable
    query_type: type[Query]
    query_param_name: str | None
    return_type: Any
    output_type: Any
    entity: EntityDefinition | None
    view: View | None = None
    selection_param_name: str | None = None

    @classmethod
    def from_handler(cls, original_func: Callable, explicit_query_type: type[Query] | None = None) -> 'QueryAnnotation':
        handler_name = getattr(original_func, '__name__', type(original_func).__name__)
        try:
            hints = callable_hints(original_func, include_extras=False)
        except (NameError, TypeError) as exc:
            raise QueryRegistrationError(f'Cannot resolve annotations of {handler_name}. {exc}') from exc
        return_type = hints.get('return')
        if return_type is None:
            raise QueryRegistrationError(
                f'@queries {handler_name!r}: handler must declare a return type annotation.',
            )

        # Detect a Query[T] parameter; an explicit_query_type from the decorator
        # (``@queries(SomeQueryType)``) covers parameterless handlers.
        query_type = explicit_query_type
        query_param_name: str | None = None
        selection_param_name: str | None = None
        for param_name, param_type in hints.items():
            if param_name == 'return':
                continue
            if param_type is SourceSelection:
                if selection_param_name is not None:
                    raise QueryRegistrationError(f'@queries {handler_name}: multiple SourceSelection parameters.')
                selection_param_name = param_name
            if _is_query_subclass(param_type):
                if query_param_name is not None:
                    raise QueryRegistrationError(
                        f'@queries {handler_name}: multiple Query parameters '
                        f'({query_param_name}: {query_type.__name__ if query_type else "?"}, '
                        f'{param_name}: {param_type.__name__})',
                    )
                if explicit_query_type is not None and explicit_query_type is not param_type:
                    raise QueryRegistrationError(
                        f'@queries {handler_name}: explicit query type '
                        f'{explicit_query_type.__name__} does not match signature parameter '
                        f'{param_name}: {param_type.__name__}',
                    )
                query_type = param_type
                query_param_name = param_name

        if query_type is None:
            raise QueryRegistrationError(
                f'@queries {handler_name!r}: handler has no Query parameter and no explicit query type. '
                'Annotate a parameter with a Query subclass, or use @app.queries(QueryType) '
                '(or @router.queries(QueryType)) for handlers without a query parameter.',
            )

        expected_return = extract_query_return_type(query_type)
        if (
            expected_return is None
            or isinstance(expected_return, TypeVar)
            or getattr(expected_return, '__parameters__', ())
            or getattr(query_type, '__parameters__', ())
        ):
            raise QueryRegistrationError(
                f'{query_type.__name__} must declare a concrete Query[T] or EntityQuery[K, V] output.',
            )
        if not _same_type(return_type, expected_return) and not _can_supply_rows(return_type, expected_return):
            raise QueryRegistrationError(
                f'@queries {handler_name}: return type {return_type} '
                f'does not match {query_type.__name__}[{expected_return}]',
            )

        entity = None
        if issubclass(query_type, EntityQuery):
            if query_param_name is None:
                raise QueryRegistrationError(
                    f'EntityQuery {query_type.__name__} requires a query parameter to receive the missing ids.',
                )
            entity = EntityDefinition.from_query(query_type, expected_return)
        return cls(
            original_func,
            query_type,
            query_param_name,
            return_type,
            expected_return,
            entity,
            selection_param_name=selection_param_name,
        )

    @property
    def is_entity(self) -> bool:
        return self.entity is not None

    @property
    def ids_field(self) -> str | None:
        return self.entity.ids_field if self.entity else None

    @property
    def entity_key_type(self) -> Any:
        return self.entity.key_type if self.entity else None

    @property
    def entity_value_type(self) -> Any:
        return self.entity.value_type if self.entity else None

    @property
    def required_entity_inputs(self) -> list[str]:
        """Parameters a direct relation cannot supply from the ID collection."""
        return [
            name for name, info in self.query_type.model_fields.items() if name != self.ids_field and info.is_required()
        ]

    @cached_property
    def output_adapter(self) -> TypeAdapter[Any]:
        try:
            return TypeAdapter(self.output_type)
        except PydanticSchemaGenerationError as exc:
            raise QueryRegistrationError(f'Cannot validate the output of {self.query_type}: {exc}') from exc

    @cached_property
    def render_target(self) -> RenderPlan | None:
        """Forward references may only be available at finalization."""
        return self.view.render if self.view is not None else classify_render(self.output_type)

    @cached_property
    def selection(self) -> SourceSelection:
        return SourceSelection(
            self.view.columns if self.view else None, derived_fields(self.output_type, self.render_target)
        )

    def __repr__(self) -> str:
        func_name = getattr(self.original_func, '__name__', str(self.original_func))
        return f'QueryAnnotation({self.return_type}, {func_name})'
