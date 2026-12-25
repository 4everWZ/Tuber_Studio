"""Optional temporary stage accent from current, verified calendar opportunities."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pydantic import Field

from ...core.live_plugins import PluginActionSpec, PluginManifest
from ...core.models import StrictModel
from ...persona.context.situation import read_situation


class DecorationRequest(StrictModel):
    opportunity_id: str = Field(min_length=1, max_length=80)
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    text: str = Field(min_length=1, max_length=36, pattern=r"^[^\x00-\x1f\x7f]+$")


class SituationalStagePlugin:
    manifest = PluginManifest(
        id="situational_stage", name="情境舞台装饰", category="capability",
        description="依据当前可核验日历机会，自由选择短文字/符号装点当前场次；不改角色原画和默认场景。",
        exclusive_slots=["none"], can_rotate=False, graceful_boundary="immediate", default_enabled=True,
        actions=[
            PluginActionSpec(action="decorate", label="本场临时装点", params_schema=DecorationRequest.model_json_schema(),
                             description="取当前日历的一项机会，自选短装饰；仅配置已核实的舞台组件，不代表观众已看到。"),
            PluginActionSpec(action="clear", label="恢复基础舞台", params_schema={"type": "object", "additionalProperties": False}),
        ],
    )

    @staticmethod
    def _scope(host):
        char = host.runtime.character
        return [host.session_id, char["id"], char["version"]]

    @staticmethod
    def _situation(host):
        return read_situation(getattr(host.runtime, "plugins", None), host.timezone())

    def status(self, host):
        decoration = host.media.situational_decoration()
        return {"active": bool(decoration and decoration["scope"] == self._scope(host)
                               and any(item["id"] == decoration["item_id"] for item in host.media.scene()["items"])),
                "decoration": decoration}

    def is_active(self, host):
        return host.media.situational_decoration() is not None

    def has_blocking_task(self, host):
        return False

    async def on_activate(self, host):
        return self.status(host)

    async def on_deactivate(self, host, *, graceful=True):
        if host.media.clear_situational_decoration():
            await host.send_overlay({"type": "scene", "scene": host.media.scene()})
        return {"active": False}

    async def on_event(self, host, event, gift_resolution=None):
        return None

    async def on_tick(self, host, *, now=None):
        decoration = host.media.situational_decoration()
        if not decoration:
            return None
        day = self._situation(host)
        if (host.state not in {"live", "paused"} or decoration["scope"] != self._scope(host)
                or decoration["opportunity"] not in day["calendar_opportunities"]):
            return await self.on_deactivate(host)
        return None

    async def execute_action(self, host, action, params=None):
        if action == "clear":
            if params:
                raise ValueError("恢复舞台不接受其他参数")
            changed = host.media.clear_situational_decoration()
            return {"active": False, "changed": changed, "summary": "临时装饰已清除" if changed else "无临时装饰"}
        if action != "decorate" or host.state != "live" or not host.session_id:
            raise ValueError("仅当前直播场次可临时装点")
        request = DecorationRequest.model_validate(params or {})
        day = self._situation(host)
        event = next((item for item in day["calendar_opportunities"]
                      if item["id"] == request.opportunity_id and item["date"] == request.date), None)
        if event is None:
            raise ValueError("所选日历机会不属于当前日期或授权已变化")
        expires = datetime.combine(date.fromisoformat(day["date"]) + timedelta(days=1), time.min,
                                   tzinfo=ZoneInfo(day["timezone"])).timestamp()
        scope = self._scope(host)
        previous = host.media.situational_decoration()
        if previous and previous["scope"] == scope and previous["opportunity"] == event and previous["text"] == request.text:
            return self.status(host) | {"changed": False, "summary": "临时舞台装饰已存在"}
        item = host.media.set_situational_decoration(scope=scope, opportunity=event, text=request.text, expires_at=expires)
        if not any(row == item for row in host.media.scene()["items"]):
            host.media.clear_situational_decoration()
            raise ValueError("舞台配置未能读回装饰")
        return self.status(host) | {"changed": True, "scene_item": item, "summary": "当前场景已配置临时装饰"}

    def available_actions(self, host):
        actions = ["clear"] if self.is_active(host) else []
        if host.state == "live" and self._situation(host)["calendar_opportunities"]:
            actions.append("decorate")
        return actions

    def prompt_context(self, host, event=None):
        situation = self._situation(host)
        active = self.status(host)
        if not situation["calendar_opportunities"] and not active["decoration"]:
            return None
        return {"opportunities": situation["calendar_opportunities"], "stage": active,
                "hint": "可自由选择是否装点。先执行具体动作，下一轮以场景读回为依据；配置不代表观众已看到。"}
