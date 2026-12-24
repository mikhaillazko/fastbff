"""Compile pure field calculations and their local dependencies."""

from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from graphlib import CycleError
from graphlib import TopologicalSorter
from inspect import Parameter
from inspect import isasyncgenfunction
from inspect import isawaitable
from inspect import iscoroutine
from inspect import iscoroutinefunction
from inspect import isgeneratorfunction
from inspect import isroutine
from inspect import signature
from typing import Any

from pydantic import validate_call

from fastbff.composition.collect import CollectionPath
from fastbff.composition.inputs import Snapshots
from fastbff.composition.keys import FieldKey
from fastbff.composition.keys import Model
from fastbff.events import add_context
from fastbff.exceptions import ResolveError
from fastbff.exceptions import ResolveRegistrationError


@dataclass(frozen=True, slots=True, eq=False)
class Derive:
    """Calculate a field from named siblings and raw columns after resolution.

    Parameters matching model field names read the merged row. Other parameters
    name raw source columns. Use synchronous, side-effect-free functions.
    Pydantic validates typed arguments, then the final model validates results.
    """

    func: Callable[..., Any]

    def __post_init__(self) -> None:
        if not callable(self.func) or isinstance(self.func, type):
            raise ResolveRegistrationError('Derive requires a function.')


@dataclass(frozen=True, slots=True)
class Argument:
    name: str
    sibling: FieldKey | None
    required: bool


@dataclass(frozen=True, slots=True)
class Derivation:
    target: FieldKey
    function: str
    call: Callable[..., Any] | CollectionPath
    arguments: tuple[Argument, ...]

    @classmethod
    def compile(cls, model: Model, name: str, marker: Derive) -> 'Derivation':
        target = FieldKey.bind(model, name)
        func = marker.func if isroutine(marker.func) else marker.func.__call__
        label = f'{model.__name__}.{name}'
        if iscoroutinefunction(func) or isgeneratorfunction(func) or isasyncgenfunction(func):
            raise ResolveRegistrationError(f'{label} requires a synchronous calculation. Use Resolve for I/O.')
        try:
            arguments = []
            for param in signature(func).parameters.values():
                if param.kind not in (Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY):
                    raise TypeError('Use named parameters for field inputs.')
                key = FieldKey.bind(model, param.name) if param.name in model.model_fields else None
                arguments.append(Argument(param.name, key, param.default is Parameter.empty))
            call = validate_call(func)
        except (NameError, TypeError, ValueError, AttributeError) as exc:
            raise ResolveRegistrationError(f'Cannot compile Derive for {label}. {exc}') from exc
        return cls(target, getattr(marker.func, '__name__', type(marker.func).__name__), call, tuple(arguments))

    def apply(self, model: Model, original: Mapping[str, Any], row: dict[str, Any], snapshots: Snapshots) -> None:
        if isinstance(self.call, CollectionPath):
            try:
                row[self.target.key(row)] = self.call.read(row, snapshots)
            except Exception as exc:
                add_context(exc, f'While collecting {model.__name__}.{self.target.name} from {self.call.path}.')
                raise
            return
        supplied = {}
        for arg in self.arguments:
            if arg.sibling is None:
                source, key = original, arg.name
            else:
                source, key = row, arg.sibling.key(row)
            if key in source:
                supplied[arg.name] = source[key]
        try:
            result = self.call(**supplied)
            if isawaitable(result):
                if iscoroutine(result):
                    result.close()
                raise ResolveError('Derive requires a synchronous result. Use Resolve for I/O.')
            row[self.target.key(row)] = result
        except Exception as exc:
            add_context(exc, f'While deriving {model.__name__}.{self.target.name} with {self.function}.')
            raise


def order_derivations(model: Model, steps: list[Derivation]) -> tuple[Derivation, ...]:
    """Only derived fields need ordering. Relations have already been merged."""
    by_name = {step.target.name: step for step in steps}
    order = TopologicalSorter[str]()
    for name, step in by_name.items():
        order.add(name, *(arg.name for arg in step.arguments if arg.name in by_name))
    try:
        return tuple(by_name[name] for name in order.static_order())
    except CycleError as exc:
        path = ' -> '.join(exc.args[1])
        raise ResolveRegistrationError(f'Cyclic Derive inputs on {model.__name__}. {path}.') from exc


def capture_inputs(steps: tuple[Derivation, ...], row: dict[str, Any], snapshots: Snapshots) -> dict[str, Any]:
    """Keep raw arguments separate when resolution overwrites a validation alias."""
    raw = {}
    for step in steps:
        for arg in step.arguments:
            key = arg.name if arg.sibling is None else arg.sibling.key(row)
            if key not in row:
                continue
            row[key] = value = snapshots.replay(row[key])
            if arg.sibling is None:
                raw[key] = value
    return raw
