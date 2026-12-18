"""L0 contract protocol for pluggable agent skill plugins."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .plugins import PluginHealth, PluginMeta


@runtime_checkable
class SkillPlugin(Protocol):
    """Protocol implemented by pluggable agent skills registering runtime tools."""

    meta: PluginMeta

    def tool_names(self) -> tuple[str, ...]: ...
    def register_tools(self, task_runtime: Any) -> None: ...
    def health(self) -> PluginHealth: ...


@dataclass(frozen=True)
class OwnerTurn:
    """Server-issued context. Never a parameter in a model or client tool schema."""

    request_id: str
    instruction: str
    conversation: str
    scope: tuple
    verify: Callable[[], None]


@runtime_checkable
class OwnerCommandPlugin(Protocol):
    """Interactive skills are deliberately separate from autonomous task tools."""

    meta: PluginMeta

    def match_owner_command(self, text: str) -> Any | None: ...
    async def handle_owner_command(self, turn: OwnerTurn, selection: Any, model: Callable) -> dict: ...
    def current_receipt(self, reference: str) -> dict | None: ...
    def health(self) -> PluginHealth: ...
