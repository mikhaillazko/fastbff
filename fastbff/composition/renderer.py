"""Merge relation batches using a precompiled model graph."""

import asyncio
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import nullcontext
from typing import Any
from typing import Protocol

from pydantic import BaseModel

from fastbff.composition.derive import capture_inputs
from fastbff.composition.plan import FieldGroup
from fastbff.composition.plan import NestedField
from fastbff.composition.plan import RenderPlan
from fastbff.composition.plan import Resolve
from fastbff.composition.plan import ResolveField
from fastbff.composition.plan import classify_render
from fastbff.events import Observer
from fastbff.events import ResolveEvent
from fastbff.events import add_context
from fastbff.exceptions import ResolveError
from fastbff.profiling import observe
from fastbff.profiling import profiling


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
    steps = plan.derivations.get(model, ())
    raw_inputs = [capture_inputs(steps, row) for row in dict_rows] if steps else []
    paths: list[Ancestors] = []
    if any(isinstance(field, NestedField) for field in all_fields):
        for i in positions:
            path = ancestors[i] if ancestors is not None else frozenset()
            node = (model, id(row_list[i]))
            if node in path:
                raise ResolveError(f'Cyclic raw row encountered while resolving {model.__name__}.')
            paths.append(path | {node})

    async def columns_for(group: FieldGroup) -> dict[str, list[Any]]:
        if not isinstance(group, NestedField):
            return await _render_resolve(model, group, dict_rows, executor)
        try:
            return {group.name: await _render_nested(plan, group, dict_rows, executor, paths)}
        except Exception as exc:
            add_context(exc, f'While resolving {model.__name__}.{group.name}.')
            raise

    groups = plan.groups[model]
    columns = {}
    if executor.parallel and len(groups) > 1:
        try:
            async with asyncio.TaskGroup() as tasks:
                running = [tasks.create_task(columns_for(group)) for group in groups]
        except ExceptionGroup as errors:
            # Preserve single exceptions (including FastAPI HTTPException).
            # Simultaneous failures retain all their tracebacks in the group.
            if len(errors.exceptions) == 1:
                raise errors.exceptions[0] from None
            raise
        for task in running:
            columns.update(task.result())
    else:
        for group in groups:
            columns.update(await columns_for(group))

    for offset, (i, row) in enumerate(zip(positions, dict_rows, strict=True)):
        # Decide presence and aliases against the original input. Another
        # field may already have written a value under the same source name.
        original = row_list[i]
        for field in all_fields:
            key = field.key(original)
            if field.source_key(original) in original or not field.has_default:
                row[key] = columns[field.name][offset]
            else:
                row.pop(key, None)
        for step in steps:
            step.apply(model, raw_inputs[offset], row)
        for name in plan.private_inputs[model]:
            row.pop(name, None)
        row_list[i] = row
    return row_list


def _is_key_iterable(value: Any) -> bool:
    return isinstance(value, Iterable) and not isinstance(value, (str, bytes, Mapping))


def _collect(
    field: ResolveField, rows: list[dict[str, Any]], normalize: Callable[[Any], Any]
) -> tuple[list[Any], set[Any]]:
    keys: list[Any] = []
    ids: set[Any] = set()
    for row in rows:
        source = field.source_key(row)
        raw = row.get(source)
        if field.many_keys:
            if raw is not None and not _is_key_iterable(raw):
                raise ResolveError(f'{field.name} requires a collection of relation keys.')
            if isinstance(raw, Iterator):
                # Another relation or a local field may read the same iterator.
                raw = row[source] = tuple(raw)
            items = [normalize(key) for key in raw if key is not None] if raw is not None else []
            ids.update(items)
            keys.append(items)
        elif raw is None:
            keys.append(None)
        else:
            key = normalize(raw)
            ids.add(key)
            keys.append(key)

    return keys, ids


async def _render_resolve(
    model: type[BaseModel], fields: tuple[ResolveField, ...], rows: list[dict[str, Any]], executor: ResolutionContext
) -> dict[str, list[Any]]:
    """Collect each column once, fetch the union and reconstruct each field independently."""
    marker = fields[0].resolve
    normalize = executor.key_normalizer(marker)
    inputs = {}
    sizes = {}
    ids: set[Any] = set()
    for field in fields:
        try:
            keys, distinct = _collect(field, rows, normalize)
        except Exception as exc:
            add_context(exc, f'While resolving {model.__name__}.{field.name}.')
            raise
        inputs[field.name] = keys
        sizes[field.name] = len(distinct)
        ids.update(distinct)

    def completed(elapsed: float, error: type[BaseException] | None) -> tuple[ResolveEvent, ...]:
        return tuple(ResolveEvent(elapsed, error, model, name, size) for name, size in sizes.items())

    observation = (
        observe(executor.on_event, completed) if executor.on_event is not None or profiling() else nullcontext()
    )
    try:
        with observation:
            result = await executor.resolve_ids(marker, frozenset(ids)) if ids else {}
            if not isinstance(result, Mapping):
                raise ResolveError(
                    f'{fields[0].name} requires a resolver returning a mapping keyed by the requested IDs.'
                )
    except Exception as exc:
        for field in fields:
            add_context(exc, f'While resolving {model.__name__}.{field.name}.')
        raise
    columns = {}
    for field in fields:
        keys = inputs[field.name]
        if field.many_keys:
            columns[field.name] = [[result[k] for k in items if k in result] for items in keys]
        elif field.is_collection:
            columns[field.name] = [result[key] if key is not None and key in result else [] for key in keys]
        else:
            columns[field.name] = [result.get(key) if key is not None else None for key in keys]
    return columns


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
    return await _render_collections(plan, field.model, field.name, values, executor, paths)


async def _render_collections(
    plan: RenderPlan,
    model: type[BaseModel],
    name: str,
    values: list[Any],
    executor: ResolutionContext,
    paths: list[Ancestors],
) -> list[Any]:
    """Batch nested rows across parents or across the values of a keyed result."""
    flat = []
    spans = []
    child_paths: list[Ancestors] = []
    for value, path in zip(values, paths, strict=True):
        if value is not None and not _is_key_iterable(value):
            raise ResolveError(f'{name} requires a collection of nested rows.')
        start = len(flat)
        if value is not None:
            flat.extend(value)
        spans.append((start, len(flat)))
        child_paths.extend([path] * (len(flat) - start))
    rendered = await _merge(plan, model, flat, executor, child_paths)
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
    if kind in ('mapping', 'mapping_list'):
        if not isinstance(result, Mapping):
            return result
        values = list(result.values())
        if kind == 'mapping_list':
            values = await _render_collections(
                plan, model_cls, model_cls.__name__, values, executor, [frozenset()] * len(values)
            )
        else:
            values = await _merge(plan, model_cls, values, executor)
        return dict(zip(result, values, strict=True))
    return (await _merge(plan, model_cls, [result], executor))[0]
