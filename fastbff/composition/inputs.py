"""Share one-shot inputs within a single traversal while keeping row copies independent."""

from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from typing import Any


def is_collection(value: Any) -> bool:
    return isinstance(value, Iterable) and not isinstance(value, (str, bytes, Mapping))


@dataclass(slots=True, eq=False)
class Snapshots:
    # Iterators can be unhashable. Retain the object so its id cannot be reused.
    _seen: dict[int, tuple[Iterator, tuple[Any, ...]]] = field(default_factory=dict)

    def replay(self, value: Any) -> Any:
        if not isinstance(value, Iterator):
            return value
        key = id(value)
        if key not in self._seen:
            self._seen[key] = (value, tuple(value))
        return self._seen[key][1]
