"""Bind field names to validation keys before rendering any rows."""

from collections.abc import Container
from dataclasses import dataclass
from dataclasses import field

from pydantic import AliasChoices
from pydantic import AliasPath
from pydantic import BaseModel

from fastbff.exceptions import ResolveRegistrationError

type Model = type[BaseModel]


def input_alias(model: Model, name: str) -> str | AliasChoices | AliasPath | None:
    if model.model_config.get('validate_by_alias') is False:
        return None
    return model.model_fields[name].validation_alias


def accepts_names(model: Model) -> bool:
    config = model.model_config
    return bool(config.get('validate_by_name', config.get('populate_by_name')))


@dataclass(frozen=True, slots=True)
class FieldKey:
    name: str
    alias: str | None
    by_name: bool = field(default=False, kw_only=True)

    @staticmethod
    def bind(model: Model, name: str) -> 'FieldKey':
        alias = input_alias(model, name)
        if isinstance(alias, (AliasChoices, AliasPath)):
            raise ResolveRegistrationError(f'{model.__name__}.{name} requires a string validation alias.')
        return FieldKey(name, alias, by_name=accepts_names(model))

    def key(self, row: Container[str]) -> str:
        if self.alias is None or (self.by_name and self.alias not in row and self.name in row):
            return self.name
        return self.alias
