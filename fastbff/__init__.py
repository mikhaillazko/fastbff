"""fastbff — declarative back-end-for-front-end on top of Pydantic + FastAPI.

Public surface
--------------

App / Router
~~~~~~~~~~~~
- :class:`FastBFF` — compose queries and expose route-specific FastAPI
  dependencies with :meth:`FastBFF.executor_for` or mount the full graph.
- :class:`QueryRouter` — local registration scope, attached via
  :meth:`FastBFF.include_router`.

Queries
~~~~~~~
- :class:`Query` — typed query object (``Query[T]``), call-level caching.
- :class:`EntityQuery` — ``Query[dict[K, V]]`` with an ids field, opting into
  entity-level caching (overlapping id sets share cached entries).
- :class:`QueryExecutor` — per-request, **async-native** dispatcher. Async
  endpoints ``await query_executor.fetch(query)``.
- :class:`SyncQueryExecutor` — sync facade for sync endpoints;
  ``sync_query_executor.fetch(query)`` bridges onto the event loop.
- :class:`QueryExecutorMock` — test double for stubbing queries.

Composition
~~~~~~~~~~~
- :class:`Resolve` — field annotation declaring how a relation field is
  populated (``Resolve(SomeEntityQuery)`` or ``Resolve(resolver=fn)``). The
  executor batches and merges rows before output validation. Parallel
  field resolution is opt-in.
- :class:`Derive` — calculate a field from raw inputs or composed siblings.
- :class:`Ancestor` — inherit a field from an enclosing response model.
- :class:`Collect` — gather values from a declared path through child models.
- :class:`QueryEvent` and :class:`ResolveEvent` — optional execution metrics.
- :func:`profile` — correlate those events for one scope and its child tasks.

Exceptions
~~~~~~~~~~
- :class:`FastBFFError` and its subclasses — see :mod:`fastbff.exceptions`.
"""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _version

from fastbff.core.inspection import QueryPlan
from fastbff.core.query import EntityQuery
from fastbff.core.query import Query
from fastbff.core.registry import QueryRouter
from fastbff.events import ExecutionEvent
from fastbff.events import QueryEvent
from fastbff.events import ResolveEvent
from fastbff.exceptions import CacheKeyError
from fastbff.exceptions import FastBFFError
from fastbff.exceptions import QueryCycleError
from fastbff.exceptions import QueryNotRegisteredError
from fastbff.exceptions import QueryRegistrationError
from fastbff.exceptions import RegistrationError
from fastbff.exceptions import ResolveError
from fastbff.exceptions import ResolveRegistrationError
from fastbff.exceptions import SourceSelectionError
from fastbff.exceptions import UnstubbedQueryError
from fastbff.execution.executor import QueryExecutor
from fastbff.execution.executor import SyncQueryExecutor
from fastbff.profiling import ExecutionProfile
from fastbff.profiling import ProfileSpan
from fastbff.profiling import profile

from .app import FastBFF
from .composition.collect import Collect
from .composition.derive import Derive
from .composition.plan import Ancestor
from .composition.plan import Resolve
from .composition.projection import SourceSelection
from .projection import Projection
from .testing import QueryExecutorMock

try:
    __version__ = _version('fastbff')
except PackageNotFoundError:  # pragma: no cover - source checkout without an install
    __version__ = '0.0.0+unknown'

__all__ = [
    '__version__',
    # App / Router
    'FastBFF',
    'QueryRouter',
    # Queries
    'EntityQuery',
    'Query',
    'QueryExecutor',
    'QueryExecutorMock',
    'SyncQueryExecutor',
    # Composition
    'Resolve',
    'Derive',
    'Ancestor',
    'Collect',
    'Projection',
    'SourceSelection',
    'QueryPlan',
    # Observability
    'ExecutionEvent',
    'ExecutionProfile',
    'ProfileSpan',
    'profile',
    'QueryEvent',
    'ResolveEvent',
    # Exceptions
    'CacheKeyError',
    'FastBFFError',
    'QueryCycleError',
    'QueryNotRegisteredError',
    'QueryRegistrationError',
    'RegistrationError',
    'ResolveError',
    'ResolveRegistrationError',
    'SourceSelectionError',
    'UnstubbedQueryError',
]
