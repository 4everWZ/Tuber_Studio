"""L0 contract protocol for pluggable agent skill plugins."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .plugins import PluginHealth, PluginMeta


@runtime_checkable
class SkillPlugin(Protocol):
    """Protocol implemented by pluggable agent skills registering runtime tools."""

    meta: PluginMeta

    def tool_names(self) -> tuple[str, ...]: ...
    def register_tools(self, task_runtime: Any) -> None: ...
    def health(self) -> PluginHealth: ...
