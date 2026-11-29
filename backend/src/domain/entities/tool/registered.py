"""Compatibility constructor for tools registered with an implicit policy."""

from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine  # noqa: UP035 - preserve the historical typing alias

from src.domain.tools import RegisteredTool as _RegisteredTool
from src.domain.tools import ToolDef, ToolParameter, ToolPolicy, ToolResult

__all__ = ["RegisteredTool", "ToolDef", "ToolFunction", "ToolParameter", "ToolPolicy", "ToolResult"]

ToolFunction = Callable[..., Coroutine[Any, Any, ToolResult]]


@dataclass
class RegisteredTool(_RegisteredTool):
    """The historical deep import supplies a fresh default policy per instance."""

    func: ToolFunction
    policy: ToolPolicy = field(default_factory=ToolPolicy)
