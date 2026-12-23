from collections.abc import Iterable
from typing import Any
from typing import ClassVar
from typing import Generic
from typing import TypeVar
from typing import get_args
from typing import get_origin

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import ValidationInfo
from pydantic import field_validator


def _specialize_output(parameters: tuple[Any, ...], output: Any, args: tuple[Any, ...]) -> Any:
    """Apply a query family's type arguments, even inside Pydantic models.

    An intermediate model such as Page[T] can have an empty __parameters__
    tuple. Let Pydantic specialize a temporary field using the query's own
    parameter order. A tuple wrapper preserves top-level Annotated metadata.
    No field is added to the query's schema or instances.
    """

    class Output(BaseModel, Generic[parameters]):
        model_config = ConfigDict(defer_build=True, arbitrary_types_allowed=True)
        __annotations__ = {'value': tuple[output]}

    bound = Output[args]
    if not isinstance(bound, type) or not issubclass(bound, BaseModel):
        raise TypeError('Cannot specialize a recursive query output.')
    return get_args(bound.model_fields['value'].annotation)[0]


# T describes only the result. Without explicit variance it is a phantom
# parameter and type checkers may accept any output shape for any query.
_Result = TypeVar('_Result', covariant=True)


class Query(BaseModel, Generic[_Result]):  # noqa: UP046 - PEP 695 cannot declare explicit covariance.
    """Typed query object. ``T`` is the validated result of executor.fetch.

    Capture the output type when the generic is specialized. Concrete
    subclasses inherit it, including entities and generic query families.

    A plain ``Query[T]`` gets call-level caching by query class and field values.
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
        if '__query_return_type__' in vars(specialized):
            return specialized  # Pydantic returned a previously specialized class.
        args = typevar_values if isinstance(typevar_values, tuple) else (typevar_values,)
        if cls is Query:
            output = args[0]
        elif cls is EntityQuery:
            output = cls.__query_return_type__[args]
        else:
            output = cls.__query_return_type__
            parameters = getattr(cls, '__parameters__', ())
            if parameters:
                output = _specialize_output(parameters, output, args)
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

    Set batch_fields = False to keep sibling relation lookups separate.
    Set max_batch_size to bound the number of missing keys in a handler call.
    """

    batch_fields: ClassVar[bool] = True
    max_batch_size: ClassVar[int | None] = None

    @field_validator('*')
    @classmethod
    def _materialize_iterables(cls, value: Any, info: ValidationInfo) -> Any:
        # Pydantic validates Iterable fields lazily. Snapshot those inputs once
        # so repeated dispatch never sees a consumed iterator or an unstable key.
        if info.field_name and get_origin(cls.model_fields[info.field_name].annotation) is Iterable:
            return tuple(value)
        return value
