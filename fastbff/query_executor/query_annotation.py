"""Compatibility imports. Prefer the public fastbff package exports."""

from fastbff.core.definitions import EntityDefinition
from fastbff.core.definitions import QueryAnnotation
from fastbff.core.definitions import extract_query_return_type

__all__ = ['EntityDefinition', 'QueryAnnotation', 'extract_query_return_type']
