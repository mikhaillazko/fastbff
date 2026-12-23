"""A view reads only its declared source columns before relation loading."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from pydantic import BaseModel

from fastbff.composition.plan import RenderPlan
from fastbff.composition.plan import model_shape
from fastbff.exceptions import ResolveError


@dataclass(frozen=True, slots=True)
class SourceSelection:
    """Raw inputs requested from a handler, including keys needed for relations.

    An ordinary fetch requests the full row (columns=None). Derived names
    identify top-level fields resolved after the source has returned.
    """

    columns: tuple[str, ...] | None = None
    derived: frozenset[str] = frozenset()


def derived_fields(output: Any, render: RenderPlan | None) -> frozenset[str]:
    """Identify names that can refer to values produced after reading a row."""
    shape = model_shape(output)
    if shape is None:
        return frozenset()
    _, model = shape
    names = set()
    if render:
        names.update(field.name for field in render.fields[model])
        names.update(step.target.name for step in render.derivations.get(model, ()))
        for name in tuple(names):
            alias = model.model_fields[name].serialization_alias
            if alias:
                names.add(alias)
    computed = model.model_computed_fields
    if isinstance(computed, Mapping):
        names.update(computed)
        names.update(info.alias for info in computed.values() if info.alias)
    else:
        # Early Pydantic 2 exposes computed fields only on instances. Avoid
        # constructing a model (and running application code) for inspection.
        for base in model.__mro__:
            if base is BaseModel:
                break
            names.update(k for k, v in vars(base).items() if isinstance(v, (property, cached_property)))
    return frozenset(names)


@dataclass(frozen=True, slots=True, eq=False)
class View:
    model: type[BaseModel]
    columns: tuple[str, ...]
    many: bool
    render: RenderPlan | None

    def select(self, result: Any) -> Any:
        """Take copies. Even a model configured to allow extras gets only its view."""
        if result is None:
            return None
        if self.many:
            if not isinstance(result, list):
                raise ResolveError(f'{self.model.__name__} projection requires a list of raw rows.')
            return [self._row(row) for row in result]
        return self._row(result)

    def _row(self, row: Any) -> dict[str, Any]:
        if not isinstance(row, Mapping):
            raise ResolveError(f'{self.model.__name__} projection requires raw mapping rows.')
        return {key: row[key] for key in self.columns if key in row}
