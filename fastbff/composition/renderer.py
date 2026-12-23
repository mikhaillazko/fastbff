"""Merge relation batches using a precompiled model graph."""

import asyncio
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import nullcontext
from typing import Any
from typing import Protocol

from pydantic import BaseModel

from fastbff.composition.plan import NestedField
from fastbff.composition.plan import RenderPlan
from fastbff.composition.plan import Resolve
from fastbff.composition.plan import ResolveField
from fastbff.composition.plan import classify_render
from fastbff.events import Observer
from fastbff.events import ResolveEvent
from fastbff.events import add_context
from fastbff.events import observe
from fastbff.exceptions import ResolveError


class ResolutionContext(Protocol):
    """Only these execution capabilities are required to compose rows."""

    parallel: bool
    on_event: Observer | None

    def key_normalizer(self, resolve: Resolve) -> Callable[[Any], Any]: ...

    async def resolve_ids(self, resolve: Resolve, ids: frozenset[Any]) -> dict[Any, Any]: ...


async def render(model: type[BaseModel], rows: Sequence[Any], executor: ResolutionContext) -> list[Any]:
    """Standalone render for callers without a query output adapter."""
    plan = classify_render(model)
    if plan is not None:
        rows = await _merge(plan, model, rows, executor)
    return [model.model_validate(row) for row in rows]


type Ancestors = frozenset[tuple[type[BaseModel], int]]


async def _merge(
    plan: RenderPlan,
    model: type[BaseModel],
    rows: Sequence[Any],
    executor: ResolutionContext,
    ancestors: list[Ancestors] | None = None,
) -> list[Any]:
    """Merge mappings only. The output adapter validates the whole result once."""
    row_list = list(rows)
    positions = [i for i, row in enumerate(row_list) if isinstance(row, Mapping)]
    if not positions:
        return row_list

    dict_rows = [dict(row_list[i]) for i in positions]

    all_fields = plan.fields[model]
    paths: list[Ancestors] = []
    if any(isinstance(field, NestedField) for field in all_fields):
        for i in positions:
            path = ancestors[i] if ancestors is not None else frozenset()
            node = (model, id(row_list[i]))
            if node in path:
                raise ResolveError(f'Cyclic raw row encountered while resolving {model.__name__}.')
            paths.append(path | {node})

    async def column_for(field: ResolveField | NestedField) -> list[Any]:
        try:
            if isinstance(field, ResolveField):
                return await _render_resolve(model, field, dict_rows, executor)
            return await _render_nested(plan, field, dict_rows, executor, paths)
        except Exception as exc:
            add_context(exc, f'While resolving {model.__name__}.{field.name}.')
            raise

    if executor.parallel and len(all_fields) > 1:
        try:
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(column_for(field)) for field in all_fields]
        except ExceptionGroup as errors:
            # Preserve single exceptions (including FastAPI HTTPException).
            # Simultaneous failures retain all their tracebacks in the group.
            if len(errors.exceptions) == 1:
                raise errors.exceptions[0] from None
            raise
        columns = [task.result() for task in tasks]
    else:
        columns = [await column_for(field) for field in all_fields]

    for field, column in zip(all_fields, columns, strict=True):
        for row, value in zip(dict_rows, column, strict=True):
            key = field.key(row)
            if key in row or not field.has_default:
                row[key] = value

    for i, row in zip(positions, dict_rows, strict=True):
        row_list[i] = row
    return row_list


def _is_key_iterable(value: Any) -> bool:
    return isinstance(value, Iterable) and not isinstance(value, (str, bytes, Mapping))


async def _render_resolve(
    model: type[BaseModel], field: ResolveField, rows: list[dict[str, Any]], executor: ResolutionContext
) -> list[Any]:
    """Phase 1+2 for one resolve field → a per-row list of substituted values."""
    normalize = executor.key_normalizer(field.resolve)
    keys: list[Any] = []
    ids: set[Any] = set()
    for row in rows:
        raw = row.get(field.key(row))
        if field.is_collection:
            if raw is not None and not _is_key_iterable(raw):
                raise ResolveError(f'{field.name} requires a collection of relation keys.')
            # Materialize once so a generator survives both collection and merge.
            items = [normalize(key) for key in raw if key is not None] if raw is not None else []
            ids.update(items)
            keys.append(items)
        elif raw is None:
            keys.append(None)
        else:
            key = normalize(raw)
            ids.add(key)
            keys.append(key)

    observation = (
        observe(executor.on_event, lambda t, e: ResolveEvent(t, e, model, field.name, len(ids)))
        if executor.on_event is not None
        else nullcontext()
    )
    with observation:
        result_map = await executor.resolve_ids(field.resolve, frozenset(ids)) if ids else {}
        if not isinstance(result_map, Mapping):
            raise ResolveError(f'{field.name} requires a resolver returning a mapping keyed by the requested IDs.')
    if field.is_collection:
        return [[result_map[k] for k in items if k in result_map] for items in keys]
    return [result_map.get(key) if key is not None else None for key in keys]


async def _render_nested(
    plan: RenderPlan,
    field: NestedField,
    rows: list[dict[str, Any]],
    executor: ResolutionContext,
    paths: list[Ancestors],
) -> list[Any]:
    """Flatten one level across the page, preserving optional values and row order."""
    values = [row.get(field.key(row)) for row in rows]
    if not field.is_collection:
        return await _merge(plan, field.model, values, executor, paths)
    flat = []
    spans = []
    child_paths: list[Ancestors] = []
    for value, path in zip(values, paths, strict=True):
        if value is not None and not _is_key_iterable(value):
            raise ResolveError(f'{field.name} requires a collection of nested rows.')
        start = len(flat)
        if value is not None:
            flat.extend(value)
        spans.append((start, len(flat)))
        child_paths.extend([path] * (len(flat) - start))
    rendered = await _merge(plan, field.model, flat, executor, child_paths)
    return [None if value is None else rendered[start:end] for value, (start, end) in zip(values, spans, strict=True)]


async def apply_render(result: Any, plan: RenderPlan, executor: ResolutionContext) -> Any:
    """Merge rows into their original result shape before final validation."""
    kind, model_cls = plan.kind, plan.root
    if result is None:
        return None
    if kind == 'list':
        if isinstance(result, (str, bytes, Mapping)) or not isinstance(result, Iterable):
            return result  # Let the output adapter report a shape mismatch.
        return await _merge(plan, model_cls, list(result), executor)
    if kind == 'mapping':
        if not isinstance(result, Mapping):
            return result
        values = await _merge(plan, model_cls, list(result.values()), executor)
        return dict(zip(result, values, strict=True))
    return (await _merge(plan, model_cls, [result], executor))[0]
