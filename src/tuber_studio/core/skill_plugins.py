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
    direct_chat: bool = False


@runtime_checkable
class OwnerCommandPlugin(Protocol):
    """Interactive skills are deliberately separate from autonomous task tools."""

    meta: PluginMeta

    def match_owner_command(self, text: str) -> Any | None: ...
    async def handle_owner_command(self, turn: OwnerTurn, selection: Any, model: Callable) -> dict: ...
    def current_receipt(self, reference: str) -> dict | None: ...
    def health(self) -> PluginHealth: ...


async def matching_commands(registry, text, *, direct_chat=False):
    matches = []
    for entry in registry.list_meta():
        if "owner_command" not in entry.capabilities or not registry.is_enabled(entry.id):
            continue
        if "direct_chat_only" in entry.capabilities and not direct_chat:
            continue
        skill = registry.get(entry.id)
        if not isinstance(skill, OwnerCommandPlugin):
            continue
        parsed = await registry.arun_isolated(entry.id, skill.match_owner_command, text)
        if parsed.ok and parsed.result is not None:
            matches.append((skill, parsed.result))
    return matches


async def execute_command(registry, skill, turn, selection, model):
    async def run():
        response = await skill.handle_owner_command(turn, selection, model)
        if not isinstance(response, dict) or not isinstance(response.get("reply_text"), str):
            raise ValueError("委派技能返回了无效结果")
        return dict(response)

    return await registry.arun_isolated(
        skill.meta.id,
        run,
        timeout_seconds=getattr(skill, "execution_timeout", 30.0),
    )
