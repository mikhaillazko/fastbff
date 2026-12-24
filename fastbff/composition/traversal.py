"""Keep the identity, order and ancestry of raw rows while visiting a level at a time."""

from collections.abc import Iterator
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from typing import Any

from fastbff.composition.derive import capture_inputs
from fastbff.composition.inputs import Snapshots
from fastbff.composition.inputs import is_collection
from fastbff.composition.keys import Model
from fastbff.composition.plan import AncestorField
from fastbff.composition.plan import NestedField
from fastbff.composition.plan import RenderPlan
from fastbff.composition.plan import ResolveField
from fastbff.events import add_context
from fastbff.exceptions import ResolveError


@dataclass(slots=True, eq=False)
class Row:
    """One occurrence of a raw mapping. A shared input can have several parents."""

    model: Model
    original: Mapping[str, Any]
    values: dict[str, Any]
    parent: 'Row | None'


@dataclass(slots=True, eq=False)
class Branch:
    """All active rows at one field path, across the entire page."""

    model: Model
    path: tuple[str, ...] = ()
    snapshots: Snapshots = field(default_factory=Snapshots)
    rows: list[Row] = field(default_factory=list)
    columns: dict[str, list[Any]] = field(default_factory=dict)
    inputs: list[dict[str, Any]] = field(default_factory=list)

    def add(self, value: Any, parent: Row | None = None) -> Any:
        if not isinstance(value, Mapping):
            return value  # Prebuilt DTOs and nulls retain their original positions.
        ancestor = parent
        while ancestor is not None:
            if ancestor.model is self.model and ancestor.original is value:
                raise ResolveError(f'Cyclic raw row encountered while resolving {self.model.__name__}.')
            ancestor = ancestor.parent
        row = Row(self.model, value, dict(value), parent)
        self.rows.append(row)
        # Attach the copy immediately. Later levels populate it in place.
        return row.values

    def collection(self, value: Any, name: str, parent: Row | None = None) -> list[Any] | None:
        if value is None:
            return None
        if not is_collection(value):
            raise ResolveError(f'{name} requires a collection of nested rows.')
        return [self.add(item, parent) for item in self.snapshots.replay(value)]

    def annotate(self, error: Exception, name: str | None = None) -> None:
        if name is not None:
            add_context(error, f'While resolving {self.model.__name__}.{name}.')
        for step in reversed(self.path):
            add_context(error, f'While resolving {step}.')

    def prepare(self, plan: RenderPlan) -> None:
        """Bind ancestor fields and preserve raw calculation inputs before resolving this level."""
        try:
            self._inherit(plan)
            steps = plan.derivations.get(self.model)
            if steps:
                self.inputs = [capture_inputs(steps, row.values, self.snapshots) for row in self.rows]
        except Exception as exc:
            self.annotate(exc)
            raise

    def _inherit(self, plan: RenderPlan) -> None:
        """Only declared ancestor fields may supply inputs to this level."""
        for destination, item in plan.inherited[self.model].items():
            for row in self.rows:
                # Ignore incoming values even when the child accepts names as well as aliases.
                row.values.pop(item.name, None)
                row.values.pop(destination, None)
                parent = row.parent
                while parent is not None:
                    source = plan.ancestor_keys.get((parent.model, item.source))
                    if source is not None:
                        key = source.key(parent.values)
                        if key in parent.values:
                            row.values[destination] = parent.values[key] = self.snapshots.replay(parent.values[key])
                        break
                    parent = parent.parent

    def children(self, plan: RenderPlan) -> Iterator['Branch']:
        for item in plan.fields[self.model]:
            if not isinstance(item, NestedField):
                continue
            child = Branch(item.model, (*self.path, f'{self.model.__name__}.{item.name}'), self.snapshots)
            column = []
            try:
                for row in self.rows:
                    value = row.values.get(item.key(row.original))
                    if item.is_collection:
                        column.append(child.collection(value, item.name, row))
                    else:
                        column.append(child.add(value, row))
            except Exception as exc:
                child.annotate(exc)
                raise
            self.columns[item.name] = column
            if child.rows:
                yield child

    def merge(self, plan: RenderPlan) -> None:
        # All readers must finish before any field overwrites a shared source.
        fields = plan.fields[self.model]
        for i, row in enumerate(self.rows):
            original = row.values.copy() if plan.inherited[self.model] else row.original
            for item in fields:
                if isinstance(item, AncestorField):
                    continue
                key = item.key(original)
                if item.source_key(original) in original or not item.has_default:
                    row.values[key] = self.columns[item.name][i]
                else:
                    row.values.pop(key, None)
        self.columns.clear()
        for name in plan.private_inputs[self.model]:
            for row in self.rows:
                row.values.pop(name, None)

    def derive(self, plan: RenderPlan) -> None:
        steps = plan.derivations[self.model]
        try:
            for row, inputs in zip(self.rows, self.inputs, strict=True):
                for step in steps:
                    step.apply(self.model, inputs, row.values, self.snapshots)
        except Exception as exc:
            self.annotate(exc)
            raise


type Batch = list[tuple[Branch, ResolveField]]


def batches(plan: RenderPlan, level: list[Branch]) -> list[Batch]:
    """Combine eligible groups by query, preserving the first occurrence's order."""
    result: list[Batch] = []
    shared: dict[type, Batch] = {}
    for branch in level:
        branch.prepare(plan)
        for group in plan.groups[branch.model]:
            if isinstance(group, NestedField):
                continue
            query = group[0].resolve.query_type
            batch: Batch = []
            if query is not None and query in plan.batchable:
                batch = shared.setdefault(query, batch)
            if not batch:
                result.append(batch)
            batch.extend((branch, item) for item in group)
    return result
