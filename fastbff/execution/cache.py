import asyncio
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import fields
from dataclasses import is_dataclass
from typing import Any

from pydantic import BaseModel

from fastbff.core.query import Query
from fastbff.events import CacheLookup
from fastbff.exceptions import CacheKeyError
from fastbff.exceptions import QueryCycleError


class _Missing:
    __slots__ = ()


MISSING = _Missing()


class _Flight:
    """One producer and its subscribers, shared by call and entity caching.

    Track dependencies between unfinished results, rather than tasks. A
    child task inherits its producer via ContextVar, so cycles through
    gather or parallel render branches are detected as well.
    """

    def __init__(self) -> None:
        self.future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.waiting: dict[_Flight, int] = {}

    def _reaches(self, other: '_Flight') -> bool:
        stack: list[_Flight] = [self]
        seen = set()
        while stack:
            current = stack.pop()
            if current is other:
                return True
            if current not in seen and not current.future.done():
                seen.add(current)
                stack.extend(current.waiting)
        return False

    @contextmanager
    def _link(self) -> Generator[None, None, None]:
        parent = _producer.get()
        if parent is None or parent.future.done() or self.future.done():
            yield
            return
        if self._reaches(parent):
            raise QueryCycleError('Cyclic query dependency. A fetch would wait for its own unfinished result.')
        # Multiple sibling fields may depend on the same in-flight query.
        parent.waiting[self] = parent.waiting.get(self, 0) + 1
        try:
            yield
        finally:
            parent.waiting[self] -= 1
            if not parent.waiting[self]:
                del parent.waiting[self]

    async def wait(self) -> Any:
        with self._link():
            return await asyncio.shield(self.future)

    async def run(self, fetcher: Callable[[], Awaitable[Any]]) -> Any:
        with self._link():
            token = _producer.set(self)
            try:
                result = await fetcher()
            except asyncio.CancelledError:
                self.future.cancel()
                raise
            except BaseException as exc:
                self.future.set_exception(exc)
                self.future.exception()  # mark retrieved even when there are no subscribers
                raise
            else:
                self.future.set_result(result)
                return result
            finally:
                _producer.reset(token)


_producer = ContextVar[_Flight | None]('fastbff_producer', default=None)


class QueryCache:
    """Dual-level result cache scoped to a single request.

    - Call-level   : memoises exact ``(func, kwargs)`` pairs.
    - Entity-level : stores individual ``dict[K, V]`` entries so overlapping id
                     sets (e.g. ``{1,2,3}`` then ``{2,3,4}``) only fetch the
                     missing ids.

    The cache is **loop-native**: every method is a coroutine and all mutations
    happen on the event loop between ``await`` points, so no thread lock is
    needed. A call or a batch of missing IDs shares one in-flight result.
    Disjoint IDs in the same bucket can progress independently.
    """

    def __init__(self) -> None:
        self._call_cache: dict[tuple, Any] = {}
        self._call_inflight: dict[tuple, _Flight] = {}
        self._entity_cache: dict[tuple, dict[Any, Any]] = {}
        self._entity_inflight: dict[tuple, dict[tuple, _Flight]] = {}

    def build_key(self, func: Any, kwargs: Any, *extra: Any) -> tuple:
        try:
            return (func, *extra, _to_hashable(kwargs))
        except RecursionError as exc:
            raise CacheKeyError('Recursive query value. Supply a finite Query.cache_key().') from exc

    def query_key(self, query: Query, ids_field: str | None = None) -> tuple:
        identity = query.cache_key()
        if identity is NotImplemented:
            identity = _model_values(query, omit=ids_field)
        return self.build_key(type(query), identity)

    async def get_or_call(
        self, key: tuple, fetcher: Callable[[], Awaitable[Any]], *, lookup: CacheLookup | None = None
    ) -> Any:
        """Return the cached result for *key*, awaiting *fetcher* only on a miss.

        Concurrent callers for the same key share one in-flight fetch: the first
        creates a :class:`asyncio.Future`, later callers await it. The future is
        resolved (or failed) once the fetch completes, so a backend call for a
        given key happens at most once per request.
        """
        if key in self._call_cache:
            if lookup is not None:
                lookup.cache = 'hit'
            return self._call_cache[key]
        inflight = self._call_inflight.get(key)
        if inflight is not None:
            if lookup is not None:
                lookup.cache = 'shared'
            return await inflight.wait()

        if lookup is not None:
            lookup.cache = 'miss'
        flight = self._call_inflight[key] = _Flight()
        try:
            result = await flight.run(fetcher)
            self._call_cache[key] = result
            return result
        finally:
            del self._call_inflight[key]

    async def get_or_fetch_entities(
        self,
        bucket_key: tuple,
        ids: frozenset[Any],
        fetcher: Callable[[frozenset[Any]], Awaitable[dict[Any, Any]]],
        *,
        lookup: CacheLookup | None = None,
    ) -> dict[Any, Any]:
        """Claim missing IDs before the first await and join existing batches.

        There is no lock around user code. The owner publishes only requested
        entries, including absences, after the whole batch succeeds.
        """
        entities = self._entity_cache.setdefault(bucket_key, {})
        pending = self._entity_inflight.setdefault(bucket_key, {})
        requested = {_to_hashable(key): key for key in ids}
        missing = {token: key for token, key in requested.items() if token not in entities and token not in pending}
        waiting = dict.fromkeys(pending[token] for token in requested if token in pending)
        if lookup is not None:
            lookup.entities(len(requested), len(missing), sum(token in pending for token in requested))

        if missing:
            flight = _Flight()
            pending.update(dict.fromkeys(missing, flight))

            async def load() -> None:
                rows = await fetcher(frozenset(missing.values()))
                fetched = {_to_hashable(key): value for key, value in rows.items()}
                entities.update({token: fetched.get(token, MISSING) for token in missing})

            try:
                await flight.run(load)
            finally:
                for token in missing:
                    del pending[token]

        for owner in waiting:
            await owner.wait()
        return {key: entities[token] for token, key in requested.items() if entities[token] is not MISSING}


def _model_values(model: BaseModel, *, omit: str | None = None) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Keep aliases and extras separate. An extra can have the same name as a field."""
    values = {name: getattr(model, name) for name in type(model).model_fields if name != omit}
    return values, model.model_extra


def _to_hashable(v: Any) -> tuple:
    """Preserve runtime types recursively, even where Python compares values equal."""
    kind = type(v)
    if isinstance(v, (list, tuple)):
        return kind, tuple(_to_hashable(i) for i in v)
    if isinstance(v, (set, frozenset)):
        return kind, frozenset(_to_hashable(i) for i in v)
    if isinstance(v, BaseModel):
        return kind, _to_hashable(_model_values(v))
    if isinstance(v, Mapping):
        return kind, frozenset((_to_hashable(k), _to_hashable(val)) for k, val in v.items())
    if is_dataclass(v) and not isinstance(v, type):
        return kind, tuple((f.name, _to_hashable(getattr(v, f.name))) for f in fields(v))
    try:
        hash(v)
    except TypeError as exc:
        raise CacheKeyError(
            f'Cannot build a cache key from {kind.__name__!r}. The value is not hashable. '
            'Use a value-based hashable type or override Query.cache_key().',
        ) from exc
    return kind, v
