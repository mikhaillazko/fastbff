"""Opt-in correlation of query and relation events within a task context."""

from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from dataclasses import dataclass
from itertools import count
from time import perf_counter
from typing import Any

from fastbff.events import ExecutionEvent
from fastbff.events import Observer
from fastbff.events import QueryEvent
from fastbff.events import ResolveEvent
from fastbff.events import emit


@dataclass(frozen=True, slots=True)
class ProfileSpan:
    """A fetch or one group of fields that shared a resolution step."""

    span_id: int
    parent_id: int | None
    start_seconds: float
    events: tuple[ExecutionEvent, ...]


class ExecutionProfile:
    """Completed operations in a single profile scope, ordered by start time."""

    def __init__(self) -> None:
        self._start = perf_counter()
        self._ids = count(1)
        self._completed: list[ProfileSpan] = []
        self._closed = False

    @property
    def spans(self) -> tuple[ProfileSpan, ...]:
        return tuple(sorted(self._completed, key=lambda span: span.span_id))

    def calls_for(self, query_type: type) -> int:
        """Count handler invocations, including chunks and failed attempts."""
        return sum(
            event.handler_calls
            for span in self._completed
            for event in span.events
            if isinstance(event, QueryEvent) and event.query_type is query_type
        )

    def queries_for(self, model: type, field: str) -> tuple[QueryEvent, ...]:
        """Direct fetches made while resolving a field, including dynamic ones."""
        spans = self.spans
        parents = {
            span.span_id
            for span in spans
            for event in span.events
            if isinstance(event, ResolveEvent) and event.model is model and event.field == field
        }
        return tuple(
            event
            for span in spans
            if span.parent_id in parents
            for event in span.events
            if isinstance(event, QueryEvent)
        )

    def to_dict(self) -> dict[str, Any]:
        """Export operation metadata using qualified names and relative times."""

        def metadata(event: ExecutionEvent) -> dict[str, Any]:
            result = asdict(event)
            for key, value in result.items():
                if isinstance(value, type):
                    result[key] = f'{value.__module__}.{value.__qualname__}'
            result['status'] = event.status
            return result

        return {
            'spans': [
                {
                    'span_id': span.span_id,
                    'parent_id': span.parent_id,
                    'start_seconds': span.start_seconds,
                    'events': [metadata(event) for event in span.events],
                }
                for span in self.spans
            ]
        }


_active: ContextVar[tuple[ExecutionProfile, int | None] | None] = ContextVar('fastbff_profile', default=None)


@contextmanager
def profile() -> Generator[ExecutionProfile, None, None]:
    """Capture a scope and its child tasks. Nested scopes collect independently."""
    trace = ExecutionProfile()
    token = _active.set((trace, None))
    try:
        yield trace
    finally:
        trace._closed = True
        _active.reset(token)


def profiling() -> bool:
    active = _active.get()
    return active is not None and not active[0]._closed


@contextmanager
def observe(
    observer: Observer | None,
    completed: Callable[[float, type[BaseException] | None], tuple[ExecutionEvent, ...]],
) -> Generator[None, None, None]:
    """Link child fetches before dispatch and preserve original exceptions."""
    active = _active.get()
    token = None
    if active is not None and not active[0]._closed:
        trace, parent_id = active
        span_id = next(trace._ids)
        token = _active.set((trace, span_id))
    start = perf_counter()
    error = None
    try:
        yield
    except BaseException as exc:
        error = type(exc)
        raise
    finally:
        if token is not None:
            _active.reset(token)
        events = completed(perf_counter() - start, error)
        if token is not None and not trace._closed:
            trace._completed.append(ProfileSpan(span_id, parent_id, start - trace._start, events))
        if observer is not None:
            for event in events:
                emit(observer, event)
