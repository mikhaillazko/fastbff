"""Compatibility imports. Prefer the public fastbff package exports."""

from fastbff.execution.executor import QueryExecutor
from fastbff.execution.executor import SyncQueryExecutor

__all__ = ['QueryExecutor', 'SyncQueryExecutor']
