from collections.abc import Iterable
from typing import Any
from typing import ClassVar
from typing import get_origin

from pydantic import BaseModel
from pydantic import ValidationInfo
from pydantic import field_validator


class Query[T](BaseModel):
    """Typed query object. ``T`` is the return type of the registered handler.

    Capture the output type when the generic is specialized. Concrete
    subclasses inherit it, including entities and generic query families.

    A plain ``Query[T]`` gets **call-level** caching (keyed by handler + args).
    To opt into **entity-level** caching (overlapping id sets share cached
    entries, only missing ids are fetched), subclass :class:`EntityQuery`.
    """

    __query_return_type__: ClassVar[Any] = None

    def cache_key(self) -> Any:
        """Override to supply a stable, value-based identity for this query.

        The default uses all model fields and extras. For an EntityQuery the
        executor tracks ids separately, so a custom key should include every
        other discriminator (such as tenant or locale) and omit the ids.
        The executor namespaces the key by concrete query class.
        """
        return NotImplemented

    def __class_getitem__(cls, typevar_values: Any) -> Any:
        """Delegate class creation to Pydantic and retain the Python type argument."""
        specialized = super().__class_getitem__(typevar_values)
        if not isinstance(specialized, type) or not issubclass(specialized, Query) or specialized is cls:
            return specialized
        args = typevar_values if isinstance(typevar_values, tuple) else (typevar_values,)
        if cls is Query:
            output = args[0]
        else:
            # E.g. EntityQuery[K, V] inherits dict[K, V] and a user-defined
            # Page[T] may inherit list[T]. Apply the generic's own parameter
            # order, which can differ from the query's parameter order.
            output = cls.__query_return_type__
            replacements = dict(zip(getattr(cls, '__parameters__', ()), args, strict=False))
            variables = getattr(output, '__parameters__', ())
            if variables:
                output = output[tuple(replacements.get(v, v) for v in variables)]
            elif any(output is p for p in replacements):
                output = replacements[output]
        specialized.__query_return_type__ = type(None) if output is None else output
        return specialized


class EntityQuery[K, V](Query[dict[K, V]]):
    """A query whose handler returns ``dict[K, V]``, opting into entity-level caching.

    Overlapping id sets across a request share cached entries and only the
    missing ids are fetched from the underlying handler; absences are
    remembered, so re-asking does not re-hit the backend. Declare a field
    holding the requested ids (conventionally named ``ids``) typed as an
    iterable of ``K``::

        class FetchUsers(EntityQuery[int, User]):
            ids: frozenset[int]

        @app.queries
        def fetch_users(query: FetchUsers, session: DBSession) -> dict[int, User]:
            ...

    Entity caching is now **explicit** — a plain ``Query[dict[K, V]]`` gets
    call-level caching only, so adding an unrelated iterable field never
    silently changes cache semantics.
    """

    @field_validator('*')
    @classmethod
    def _materialize_iterables(cls, value: Any, info: ValidationInfo) -> Any:
        # Pydantic validates Iterable fields lazily. Snapshot those inputs once
        # so repeated dispatch never sees a consumed iterator or an unstable key.
        if info.field_name and get_origin(cls.model_fields[info.field_name].annotation) is Iterable:
            return tuple(value)
        return value
