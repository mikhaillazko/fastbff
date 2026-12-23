"""A named slot takes a resolved value. None binds the executor itself."""

from collections.abc import Callable
from collections.abc import Mapping

type HandlerBindings = Mapping[Callable, Mapping[str, str | None]]
