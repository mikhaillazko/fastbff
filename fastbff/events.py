"""Optional synchronous, payload-free execution observations."""

import logging
from asyncio import CancelledError
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from inspect import iscoroutinefunction
from time import perf_counter
from typing import Literal

_logger = logging.getLogger(__name__)

type CacheOutcome = Literal['hit', 'miss', 'shared', 'partial']


@dataclass(frozen=True, slots=True)
class _Event:
    duration_seconds: float
    error_type: type[BaseException] | None

    @property
    def status(self) -> Literal['ok', 'error', 'cancelled']:
        if self.error_type is None:
            return 'ok'
        return 'cancelled' if issubclass(self.error_type, CancelledError) else 'error'


@dataclass(frozen=True, slots=True)
class QueryEvent(_Event):
    """One completed fetch. Counts describe distinct keys in an entity request."""

    query_type: type
    cache: CacheOutcome | None
    requested: int | None
    missing: int | None
    shared: int | None


@dataclass(frozen=True, slots=True)
class ResolveEvent(_Event):
    """One planned relation batch, including a batch with no keys."""

    model: type
    field: str
    batch_size: int


type ExecutionEvent = QueryEvent | ResolveEvent
type Observer = Callable[[ExecutionEvent], None]


@dataclass(slots=True)
class CacheLookup:
    """Per-fetch counters. Never share them between concurrent calls."""

    cache: CacheOutcome | None = None
    requested: int | None = None
    missing: int | None = None
    shared: int | None = None

    def entities(self, requested: int, missing: int, shared: int) -> None:
        self.requested, self.missing, self.shared = requested, missing, shared
        if not missing and not shared:
            self.cache = 'hit'
        elif missing == requested:
            self.cache = 'miss'
        elif shared == requested:
            self.cache = 'shared'
        else:
            self.cache = 'partial'


def check_observer(observer: Observer | None) -> None:
    if observer is not None and (
        not callable(observer) or iscoroutinefunction(observer) or iscoroutinefunction(observer.__call__)
    ):
        raise TypeError('on_event must be a synchronous callable.')


def _emit(observer: Observer, event: ExecutionEvent) -> None:
    try:
        observer(event)
    except Exception as exc:
        # A traceback here could include the original handler's inputs.
        _logger.error('fastbff on_event observer failed (%s)', type(exc).__name__)


@contextmanager
def observe(
    observer: Observer,
    event: Callable[[float, type[BaseException] | None], ExecutionEvent],
) -> Generator[None, None, None]:
    """Record completion while preserving the original return value or failure."""
    start = perf_counter()
    error = None
    try:
        yield
    except BaseException as exc:
        error = type(exc)
        raise
    finally:
        _emit(observer, event(perf_counter() - start, error))


@contextmanager
def observe_fields(observer: Observer, model: type, sizes: dict[str, int]) -> Generator[None, None, None]:
    """Keep per-field key counts even when multiple fields share one fetch."""
    start = perf_counter()
    error = None
    try:
        yield
    except BaseException as exc:
        error = type(exc)
        raise
    finally:
        duration = perf_counter() - start
        for name, size in sizes.items():
            _emit(observer, ResolveEvent(duration, error, model, name, size))


def add_context(exc: Exception, message: str) -> None:
    """Preserve exception types and avoid duplicate notes from shared flights."""
    if message not in getattr(exc, '__notes__', ()):
        exc.add_note(message)
