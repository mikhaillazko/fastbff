"""Collect an explicit path through completed children without executing more queries."""

from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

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

    def read(self, row: dict[str, Any]) -> list[Any]:
        """Only copy a raw path if we must replay a one-shot iterator for another reader."""
        results = []

        def visit(value: Any, index: int, depth: int) -> Any:
            if value is None:
                return None
            if depth:
                if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
                    raise ResolveError(f'Collect({self.path!r}) expected a collection.')
                items = []
                changed = isinstance(value, Iterator)
                for item in value:
                    child = visit(item, index, depth - 1)
                    changed |= child is not item
                    items.append(child)
                return items if changed else value
            if index == len(self.segments):
                results.append(value)
                return value
            segment = self.segments[index]
            if isinstance(value, BaseModel):
                visit(getattr(value, segment.key.name), index + 1, segment.depth)
                return value
            if not isinstance(value, Mapping):
                raise ResolveError(f'Collect({self.path!r}) expected a row at {segment.key.name!r}.')
            key = segment.key.key(value)
            original = value.get(key)
            child = visit(original, index + 1, segment.depth)
            if child is not original:
                return {**value, key: child}
            return value

        first = self.segments[0]
        key = first.key.key(row)
        if key in row:
            row[key] = visit(row[key], 1, first.depth)
        return results
