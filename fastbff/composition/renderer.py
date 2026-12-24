"""Merge relation batches using a precompiled model graph."""

import asyncio
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import nullcontext
from typing import Any
from typing import Protocol

from pydantic import BaseModel

from fastbff.composition.plan import RenderPlan
from fastbff.composition.plan import Resolve
from fastbff.composition.plan import ResolveField
from fastbff.composition.plan import classify_render
from fastbff.composition.traversal import Batch
from fastbff.composition.traversal import Branch
from fastbff.composition.traversal import Row
from fastbff.composition.traversal import batches
from fastbff.composition.traversal import is_collection
from fastbff.events import Observer
from fastbff.events import ResolveEvent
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
        root = Branch(model)
        rows = [root.add(row) for row in rows]
        await _traverse(plan, root, executor)
    return [model.model_validate(row) for row in rows]


async def _traverse(plan: RenderPlan, root: Branch, executor: ResolutionContext) -> None:
    """Load a whole level before descending. Parent calculations see completed children."""
    level = [root] if root.rows else []
    pending = []
    while level:
        await _resolve_level(batches(plan, level), executor)
        children = []
        calculations = []
        for branch in level:
            children.extend(branch.children(plan))
            branch.merge(plan)
            if branch.inputs:
                calculations.append(branch)
        if calculations:
            pending.append(calculations)
        level = children

    for calculations in reversed(pending):
        for branch in calculations:
            branch.derive(plan)


async def _resolve_level(groups: list[Batch], executor: ResolutionContext) -> None:
    if not executor.parallel or len(groups) < 2:
        for group in groups:
            await _render_resolve(group, executor)
        return
    try:
        async with asyncio.TaskGroup() as tasks:
            running = [tasks.create_task(_render_resolve(group, executor)) for group in groups]
    except ExceptionGroup as errors:
        # Keep a single HTTPException intact, and all tracebacks for concurrent failures.
        if len(errors.exceptions) == 1:
            raise errors.exceptions[0] from None
        raise
    for task in running:
        task.result()  # A child may have cancelled itself.


def _collect(field: ResolveField, rows: list[Row], normalize: Callable[[Any], Any]) -> tuple[list[Any], set[Any]]:
    keys: list[Any] = []
    ids: set[Any] = set()
    for node in rows:
        row = node.values
        source = field.source_key(row)
        raw = row.get(source)
        if field.many_keys:
            if raw is not None and not is_collection(raw):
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


async def _render_resolve(batch: Batch, executor: ResolutionContext) -> None:
    """Collect each column independently and distribute one response by normalized key."""
    marker = batch[0][1].resolve
    normalize = executor.key_normalizer(marker)
    inputs = []
    sizes = []
    ids: set[Any] = set()
    for branch, item in batch:
        try:
            keys, distinct = _collect(item, branch.rows, normalize)
        except Exception as exc:
            branch.annotate(exc, item.name)
            raise
        inputs.append(keys)
        sizes.append(len(distinct))
        ids.update(distinct)

    def completed(elapsed: float, error: type[BaseException] | None) -> tuple[ResolveEvent, ...]:
        return tuple(
            ResolveEvent(elapsed, error, branch.model, item.name, size)
            for (branch, item), size in zip(batch, sizes, strict=True)
        )

    observation = (
        observe(executor.on_event, completed) if executor.on_event is not None or profiling() else nullcontext()
    )
    try:
        with observation:
            result = await executor.resolve_ids(marker, frozenset(ids)) if ids else {}
            if not isinstance(result, Mapping):
                raise ResolveError(
                    f'{batch[0][1].name} requires a resolver returning a mapping keyed by the requested IDs.'
                )
    except Exception as exc:
        for branch, item in batch:
            branch.annotate(exc, item.name)
        raise
    for (branch, item), keys in zip(batch, inputs, strict=True):
        if item.many_keys:
            values = [[result[k] for k in items if k in result] for items in keys]
        elif item.is_collection:
            values = [result[key] if key is not None and key in result else [] for key in keys]
        else:
            values = [result.get(key) if key is not None else None for key in keys]
        branch.columns[item.name] = values


async def apply_render(result: Any, plan: RenderPlan, executor: ResolutionContext) -> Any:
    """Copy the outer shape and attach mutable row copies at their original positions."""
    if result is None:
        return None
    root = Branch(plan.root)
    if plan.kind == 'list':
        if not is_collection(result):
            return result  # Let the output adapter report a shape mismatch.
        output = [root.add(row) for row in result]
    elif plan.kind in ('mapping', 'mapping_list'):
        if not isinstance(result, Mapping):
            return result
        if plan.kind == 'mapping_list':
            output = {key: root.collection(value, plan.root.__name__) for key, value in result.items()}
        else:
            output = {key: root.add(value) for key, value in result.items()}
    else:
        output = root.add(result)
    await _traverse(plan, root, executor)
    return output
