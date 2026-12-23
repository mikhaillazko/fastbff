"""A view reads only its declared source columns before relation loading."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from fastbff.composition.plan import RenderPlan
from fastbff.exceptions import ResolveError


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
