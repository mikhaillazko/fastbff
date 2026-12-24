"""Collect an explicit path through completed children without executing more queries."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from fastbff.composition.inputs import Snapshots
from fastbff.composition.inputs import is_collection
from fastbff.composition.keys import FieldKey
from fastbff.exceptions import ResolveError
from fastbff.exceptions import ResolveRegistrationError


@dataclass(frozen=True, slots=True)
class Collect:
    """Gather non-null descendant values in order, flattening each collection on the path."""

    path: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.path, str)
            or '.' not in self.path
            or not all(p.isidentifier() for p in self.path.split('.'))
        ):
            raise ResolveRegistrationError("Collect requires a descendant field path such as 'tickets.owner'.")


@dataclass(frozen=True, slots=True)
class Segment:
    key: FieldKey
    depth: int


@dataclass(frozen=True, slots=True)
class CollectionPath:
    path: str
    segments: tuple[Segment, ...]

    def read(self, row: dict[str, Any], snapshots: Snapshots) -> list[Any]:
        """Only copy a raw path if we must replay a one-shot iterator for another reader."""
        results = []
        first = self.segments[0]
        key = first.key.key(row)
        if key in row:
            row[key] = self._visit(row[key], 1, first.depth, snapshots, results)
        return results

    def _visit(self, value: Any, index: int, depth: int, snapshots: Snapshots, results: list[Any]) -> Any:
        # Recursion here is bounded by the declared path, independent of the raw tree's depth.
        if value is None:
            return None
        if depth:
            if not is_collection(value):
                raise ResolveError(f'Collect({self.path!r}) expected a collection.')
            value = snapshots.replay(value)
            if depth == 1 and index == len(self.segments):
                results.extend(item for item in value if item is not None)
                return value
            items = []
            changed = False
            for item in value:
                child = self._visit(item, index, depth - 1, snapshots, results)
                changed |= child is not item
                items.append(child)
            return items if changed else value
        if index == len(self.segments):
            results.append(value)
            return value
        segment = self.segments[index]
        if isinstance(value, BaseModel):
            self._visit(getattr(value, segment.key.name), index + 1, segment.depth, snapshots, results)
            return value
        if not isinstance(value, Mapping):
            raise ResolveError(f'Collect({self.path!r}) expected a row at {segment.key.name!r}.')
        key = segment.key.key(value)
        original = value.get(key)
        child = self._visit(original, index + 1, segment.depth, snapshots, results)
        if child is not original:
            return {**value, key: child}
        return value
