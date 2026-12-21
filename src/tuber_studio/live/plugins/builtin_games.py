"""Generic GameAdapterPlugin wrapping BaseGameAdapter implementations into LivePlugin."""

from __future__ import annotations

from typing import Any

from ...core.live_plugins import (
    GiftResolution,
    LiveSessionHost,
    PluginActionSpec,
    PluginEventOutcome,
    PluginManifest,
)
from ..games.game_livestream import BaseGameAdapter, GameLivestreamService


def _event_field(event: Any, key: str, default: Any = "") -> Any:
    if isinstance(event, dict):
        return event.get(key, default)
    return getattr(event, key, default)


def _stage_blocked_by_show(host: LiveSessionHost, self_id: str) -> bool:
    registry = getattr(host, "plugin_registry", None)
    if registry is None:
        return False
    for pid, plugin in registry._plugins.items():
        if pid == self_id:
            continue
        if "stage_activity" in plugin.manifest.exclusive_slots:
            try:
                if plugin.has_blocking_task(host):
                    return True
            except Exception:
                continue
    return False


class GameAdapterPlugin:
    """Generic LivePlugin wrapper exposing any BaseGameAdapter dynamically."""

    def __init__(self, adapter: BaseGameAdapter) -> None:
        self.game_id = str(adapter.name)
        raw_actions = sorted(getattr(adapter, "actions", ()) or ())
        actions = [
            PluginActionSpec(
                action=act,
                label=act,
                description=f"在 {adapter.display_name} 中执行动作 {act}",
            )
            for act in raw_actions
        ]
        actions.append(
            PluginActionSpec(
                action="step",
                label="推进一步游戏决策",
                description=f"推进 {adapter.display_name} 的一次自动决策",
            )
        )
        self.manifest = PluginManifest(
            id=self.game_id,
            name=str(adapter.display_name),
            category="game",
            description=f"{adapter.display_name} 游戏直播适配器插件",
            exclusive_slots=["stage_activity"],
            can_rotate=True,
            graceful_boundary="step_end",
            default_enabled=True,
            default_layout="game",
            actions=actions,
        )

    def _adapter(self, host: LiveSessionHost) -> BaseGameAdapter | None:
        return host.game_livestream.adapters.get(self.game_id)

    def status(self, host: LiveSessionHost) -> dict[str, Any]:
        adapter = self._adapter(host)
        if adapter is None:
            return {"game": self.game_id, "active": False}
        return adapter.get_status() | {"active": self.is_active(host)}

    def is_active(self, host: LiveSessionHost) -> bool:
        return bool(
            host.game_livestream.is_active()
            and host.game_livestream.active_game_id == self.game_id
        )

    def has_blocking_task(self, host: LiveSessionHost) -> bool:
        adapter = self._adapter(host)
        return bool(self.is_active(host) and adapter is not None and adapter.priority_tasks)

    async def on_activate(self, host: LiveSessionHost) -> dict[str, Any]:
        if host.game_livestream.active_game_id != self.game_id:
            return host.game_livestream.switch_game(self.game_id, reason="插件激活切换")
        return {"current_game_id": self.game_id, "status": self.status(host)}

    async def on_deactivate(self, host: LiveSessionHost, *, graceful: bool = True) -> dict[str, Any]:
        adapter = self._adapter(host)
        if not graceful and adapter is not None:
            adapter.priority_tasks.clear()
        return {"plugin_id": self.manifest.id, "graceful": graceful}

    async def on_event(
        self,
        host: LiveSessionHost,
        event: Any,
        gift_resolution: GiftResolution | None = None,
    ) -> PluginEventOutcome | None:
        if host.state == "winding_down":
            return None
        ev_type = _event_field(event, "type")
        display_name = str(_event_field(event, "display_name", "观众") or "观众")

        if (
            gift_resolution is not None
            and gift_resolution.executed
            and gift_resolution.target_plugin_id == self.game_id
        ):
            res = gift_resolution.effect_result
            return PluginEventOutcome(
                plugin_id=self.manifest.id,
                kind="game_action",
                needs_llm_reply=True,
                summary=f"{display_name} 通过礼物触发 {self.manifest.name} 动作",
                data=dict(res),
                suppress_further_dispatch=True,
            )

        if _stage_blocked_by_show(host, self.game_id):
            return None

        target_gid, _ = host.interactive_rules.match_game_switch(event)
        if target_gid == self.game_id and target_gid != host.game_livestream.active_game_id:
            reason = f"{display_name} {'送礼' if ev_type == 'gift' else '弹幕'}点播"
            sw_info = host.game_livestream.switch_game(self.game_id, reason=reason)
            return PluginEventOutcome(
                plugin_id=self.manifest.id,
                kind="game_switch",
                needs_llm_reply=True,
                summary=f"{display_name} 请求切换游戏至 {self.manifest.name}",
                data=dict(sw_info),
                fallback_text=sw_info.get("spoken_text"),
                suppress_further_dispatch=True,
            )

        if ev_type == "gift" and host.game_livestream.active_game_id == self.game_id:
            action, label = host.interactive_rules.match_game_action(event, self.game_id)
            if action and label:
                gname, _, _ = host.interactive_rules.extract_gift_info(event)
                act_info = host.game_livestream.handle_gift_action(
                    action, label, display_name, gname
                )
                return PluginEventOutcome(
                    plugin_id=self.manifest.id,
                    kind="game_action",
                    needs_llm_reply=True,
                    summary=f"{display_name} 送礼触发 {self.manifest.name} 动作：{label}",
                    data=dict(act_info),
                    fallback_text=act_info.get("spoken_text"),
                    suppress_further_dispatch=True,
                )
        return None

    async def on_tick(self, host: LiveSessionHost, *, now: float | None = None) -> dict[str, Any] | None:
        return None

    async def execute_action(
        self,
        host: LiveSessionHost,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if host.game_livestream.active_game_id != self.game_id:
            host.game_livestream.switch_game(self.game_id, reason="动作调用切换")
        if action == "step":
            return host.game_livestream.step_game()
        return host.game_livestream.manual_action(action, params)

    def prompt_context(self, host: LiveSessionHost, event: Any = None) -> dict[str, Any] | None:
        if not self.is_active(host):
            return None
        return {"game_id": self.game_id, "summary": host.game_livestream.get_context_prompt()}


def build_game_plugins(game_livestream: GameLivestreamService) -> list[GameAdapterPlugin]:
    """Instantiate GameAdapterPlugin wrappers for every registered game adapter."""
    return [GameAdapterPlugin(adapter) for adapter in game_livestream.adapters.values()]
