"""Resolve a declaration in its defining module without retaining global references."""

from collections.abc import Callable
from inspect import isroutine
from typing import Any
from typing import get_type_hints


def callable_hints(func: Callable, *, include_extras: bool = True) -> dict[str, Any]:
    """Get type hints for a function, bound method or callable instance."""
    target = func if isroutine(func) or isinstance(func, type) else func.__call__
    return get_type_hints(target, include_extras=include_extras)
