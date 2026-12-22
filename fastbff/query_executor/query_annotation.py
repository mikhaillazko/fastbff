import types as builtin_types
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set
from functools import cached_property
from typing import Annotated
from typing import Any
from typing import TypeGuard
from typing import Union
from typing import get_args
from typing import get_origin
from typing import get_type_hints
from typing import is_typeddict

from pydantic import BaseModel
from pydantic import PydanticSchemaGenerationError
from pydantic import TypeAdapter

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


def _can_supply_rows(actual: Any, expected: Any) -> bool:
    """Allow raw mappings only at a matching DTO position."""
    if actual != _strip_none(actual) and expected == _strip_none(expected):
        return False
    actual, expected = _strip_none(actual), _strip_none(expected)
    if get_origin(expected) in (list, dict):
        if get_origin(expected) != get_origin(actual):
            return False
        raw_args, output_args = get_args(actual), get_args(expected)
        return bool(
            raw_args
            and output_args
            and raw_args[:-1] == output_args[:-1]
            and _can_supply_rows(raw_args[-1], output_args[-1])
        )
    return (
        isinstance(expected, type)
        and issubclass(expected, BaseModel)
        and (is_typeddict(actual) or (get_origin(actual) or actual) in (dict, Mapping))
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


class QueryAnnotation:
    """Metadata gathered once when a ``@queries`` function is registered.

    Stores the handler and all derived type metadata so that lookups in
    :class:`QueryExecutor` need no further reflection: whether the query opts
    into entity-level caching (an :class:`EntityQuery` subclass) and, lazily,
    whether its result model needs the render pipeline.
    """

    def __init__(self, original_func: Callable, explicit_query_type: type[Query] | None = None) -> None:
        self.original_func = original_func
        hints = get_type_hints(original_func)
        return_type = hints.get('return')
        if return_type is None:
            raise QueryRegistrationError(
                f'@queries {original_func.__name__!r}: handler must declare a return type annotation.',
            )
        self.return_type: type = return_type

        # Detect a Query[T] parameter; an explicit_query_type from the decorator
        # (``@queries(SomeQueryType)``) covers parameterless handlers.
        self.query_type: type | None = explicit_query_type
        self.query_param_name: str | None = None
        for param_name, param_type in hints.items():
            if param_name == 'return':
                continue
            if _is_query_subclass(param_type):
                if self.query_param_name is not None:
                    raise QueryRegistrationError(
                        f'@queries {original_func.__name__}: multiple Query parameters '
                        f'({self.query_param_name}: {self.query_type.__name__ if self.query_type else "?"}, '
                        f'{param_name}: {param_type.__name__})',
                    )
                if explicit_query_type is not None and explicit_query_type is not param_type:
                    raise QueryRegistrationError(
                        f'@queries {original_func.__name__}: explicit query type '
                        f'{explicit_query_type.__name__} does not match signature parameter '
                        f'{param_name}: {param_type.__name__}',
                    )
                self.query_type = param_type
                self.query_param_name = param_name

        if self.query_type is None:
            handler_name = getattr(original_func, '__name__', type(original_func).__name__)
            raise QueryRegistrationError(
                f'@queries {handler_name!r}: handler has no Query parameter and no explicit query type. '
                'Annotate a parameter with a Query subclass, or use @app.queries(QueryType) '
                '(or @router.queries(QueryType)) for handlers without a query parameter.',
            )

        expected_return = extract_query_return_type(self.query_type)
        self.output_type = expected_return if expected_return is not None else self.return_type
        target = _without_metadata(self.output_type)
        if self.return_type != target and not _can_supply_rows(self.return_type, target):
            raise QueryRegistrationError(
                f'@queries {original_func.__name__}: return type {self.return_type} '
                f'does not match {self.query_type.__name__}[{expected_return}]',
            )

        # Entity-level caching is explicit opt-in: only EntityQuery subclasses.
        self.is_entity: bool = False
        self.entity_key_type: Any = None
        self.entity_value_type: Any = None
        self.ids_field: str | None = None
        self.key_adapter: TypeAdapter[Any] | None = None
        self.ids_container: Callable = frozenset
        if issubclass(self.query_type, EntityQuery):
            if self.query_param_name is None:
                raise QueryRegistrationError(
                    f'EntityQuery {self.query_type.__name__} requires a query parameter to receive the missing ids.',
                )
            if get_origin(expected_return) is not dict:
                raise QueryRegistrationError(f'{self.query_type.__name__} must declare EntityQuery[K, V].')
            key_type, value_type = get_args(expected_return)
            self.entity_key_type = key_type
            self.entity_value_type = _strip_none(value_type)
            self.key_adapter = TypeAdapter(key_type)
            self.ids_field = _find_ids_field(self.query_type, key_type)
            origin = get_origin(self.query_type.model_fields[self.ids_field].annotation)
            if origin in (list, tuple, set):
                self.ids_container = origin
            elif origin is Sequence:
                self.ids_container = tuple
            self.is_entity = True

        # Lazy render classification — a model referenced as a return type may
        # not be fully constructed when the decorator fires (forward refs).
        self._render_cache: tuple[Any, ...] = ()

    @cached_property
    def output_adapter(self) -> TypeAdapter[Any]:
        try:
            return TypeAdapter(self.output_type)
        except PydanticSchemaGenerationError as exc:
            raise QueryRegistrationError(f'Cannot validate the output of {self.query_type}: {exc}') from exc

    @property
    def render_target(self) -> tuple[str, Any] | None:
        """Whether handler results should go through :func:`fastbff.resolve.render`.

        Source of truth is ``Query[T].T`` — the *output* contract — so a handler
        can honestly declare ``-> list[dict[str, Any]]`` while the framework
        validates to ``Model`` at the dispatch boundary. ``None`` for primitives, and models without ``Resolve`` fields. Cached.
        """
        if not self._render_cache:
            from fastbff.resolve import classify_render

            self._render_cache = (classify_render(_without_metadata(self.output_type)),)
        return self._render_cache[0]

    def __repr__(self) -> str:
        func_name = getattr(self.original_func, '__name__', str(self.original_func))
        return f'QueryAnnotation({self.return_type}, {func_name})'
