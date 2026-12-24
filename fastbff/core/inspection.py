"""Public, immutable descriptions of compiled plans. No dependency values."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict
from dataclasses import dataclass
from typing import Any

from fastbff.composition.collect import CollectionPath
from fastbff.composition.plan import AncestorField
from fastbff.composition.plan import NestedField
from fastbff.core.compiler import ExecutionPlan


@dataclass(frozen=True, slots=True)
class PlanCall:
    name: str
    dependencies: tuple[str, ...]
    uses_executor: bool

    def __str__(self) -> str:
        args = ', '.join(self.dependencies)
        dynamic = ' [dynamic fetches possible]' if self.uses_executor else ''
        return f'{self.name}({args}){dynamic}'


@dataclass(frozen=True, slots=True)
class PlanField:
    """One relation or nested model edge, retained once even for recursive DTOs."""

    model: type
    field: str
    source: str
    collection: bool
    query_type: type | None = None
    resolver: PlanCall | None = None
    nested: type | None = None
    batch_fields: tuple[str, ...] = ()
    inferred: bool = False
    many_keys: bool | None = None
    inherited: bool = False

    def __str__(self) -> str:
        if self.inherited:
            return f'{self.model.__name__}.{self.field} <- ancestor.{self.source}'
        target = self.query_type or self.nested
        label = target.__name__ if target else str(self.resolver)
        source = f' from {self.source}' if self.source != self.field else ''
        many = '[]' if self.collection else ''
        grouped = ' [one key]' if self.collection and self.many_keys is False else ''
        batch = f' [batch {", ".join(self.batch_fields)}]' if len(self.batch_fields) > 1 else ''
        inferred = ' [inferred]' if self.inferred else ''
        return f'{self.model.__name__}.{self.field}{many}{source} -> {label}{grouped}{inferred}{batch}'


@dataclass(frozen=True, slots=True)
class PlanDerivation:
    """A local calculation in execution order, with no callable or input values."""

    model: type
    field: str
    function: str
    parameters: tuple[str, ...]
    raw_inputs: tuple[str, ...]
    path: str | None = None

    def __str__(self) -> str:
        if self.path is not None:
            return f'{self.model.__name__}.{self.field} <- collect({self.path})'
        args = ', '.join(f'row.{name}' if name in self.raw_inputs else name for name in self.parameters)
        return f'{self.model.__name__}.{self.field} <- {self.function}({args})'


@dataclass(frozen=True, slots=True)
class PlanQuery:
    query_type: type
    handler: PlanCall
    fields: tuple[PlanField, ...]
    max_batch_size: int | None = None
    view: type | None = None
    columns: tuple[str, ...] = ()
    selection_parameter: str | None = None
    derivations: tuple[PlanDerivation, ...] = ()


@dataclass(frozen=True, slots=True)
class QueryPlan:
    """Static dependencies in registration order. Dynamic calls are opaque."""

    roots: tuple[type, ...]
    queries: tuple[PlanQuery, ...]
    parallel: bool

    def dependents_of(self, query_type: type) -> tuple[type, ...]:
        """Find queries that depend directly or transitively on this loader."""
        parents: dict[type, set[type]] = defaultdict(set)
        for query in self.queries:
            for edge in query.fields:
                if edge.query_type is not None:
                    parents[edge.query_type].add(query.query_type)
        seen = {query_type}
        todo = [query_type]
        while todo:
            for parent in parents[todo.pop()] - seen:
                seen.add(parent)
                todo.append(parent)
        seen.remove(query_type)
        return tuple(q.query_type for q in self.queries if q.query_type in seen)

    def to_dict(self) -> dict[str, Any]:
        """Use qualified names for JSON export, without serializing callables."""

        def qualified(t: type) -> str:
            return f'{t.__module__}.{t.__qualname__}'

        def names(items: list[tuple[str, Any]]) -> dict[str, Any]:
            return {k: qualified(v) if isinstance(v, type) else v for k, v in items}

        return {
            'roots': [qualified(root) for root in self.roots],
            'queries': [asdict(query, dict_factory=names) for query in self.queries],
            'parallel': self.parallel,
        }

    def __str__(self) -> str:
        mode = 'parallel' if self.parallel else 'sequential'
        lines = [f'Roots ({mode}) ' + ', '.join(q.__name__ for q in self.roots)]
        for query in self.queries:
            view = f' -> {query.view.__name__} ({", ".join(query.columns)})' if query.view else ''
            selection = f' [SourceSelection {query.selection_parameter}]' if query.selection_parameter else ''
            lines.append(f'{query.query_type.__name__} -> {query.handler}{view}{selection}')
            lines.extend(f'  {edge}' for edge in query.fields)
            lines.extend(f'  {step}' for step in query.derivations)
        return '\n'.join(lines)


def describe_plan(plan: ExecutionPlan, roots: frozenset[type]) -> QueryPlan:
    def call(func: Callable) -> PlanCall:
        bindings = plan.bindings[func]
        return PlanCall(
            getattr(func, '__name__', type(func).__name__),
            tuple(name for name, slot in bindings.items() if slot is not None),
            None in bindings.values(),
        )

    queries = []
    for query_type, entry in plan.queries.items():
        fields = []
        calculations = []
        render = entry.render_target
        view = entry.view
        if render:
            for model, items in render.fields.items():
                batches = {}
                for group in render.groups[model]:
                    if isinstance(group, tuple):
                        names = tuple(field.name for field in group)
                        batches.update((name, names) for name in names)
                for item in items:
                    if isinstance(item, AncestorField):
                        fields.append(PlanField(model, item.name, item.source, item.is_collection, inherited=True))
                        continue
                    source = item.source_key(view.columns if view and view.model is model else ())
                    args = model, item.name, source, item.is_collection
                    if isinstance(item, NestedField):
                        fields.append(PlanField(*args, nested=item.model))
                    else:
                        marker = item.resolve
                        resolver = call(marker.resolver) if marker.resolver is not None else None
                        fields.append(
                            PlanField(
                                *args,
                                query_type=marker.query_type,
                                resolver=resolver,
                                batch_fields=batches[item.name],
                                inferred=item.inferred,
                                many_keys=item.many_keys,
                            )
                        )
                for step in render.derivations.get(model, ()):
                    calculations.append(
                        PlanDerivation(
                            model,
                            step.target.name,
                            step.function,
                            tuple(arg.name for arg in step.arguments),
                            tuple(arg.name for arg in step.arguments if arg.sibling is None),
                            step.call.path if isinstance(step.call, CollectionPath) else None,
                        )
                    )
        limit = entry.entity.max_batch_size if entry.entity else None
        queries.append(
            PlanQuery(
                query_type,
                call(entry.original_func),
                tuple(fields),
                limit,
                view.model if view else None,
                view.columns if view else (),
                entry.selection_param_name,
                tuple(calculations),
            )
        )
    return QueryPlan(tuple(t for t in plan.queries if t in roots), tuple(queries), plan.parallel)
