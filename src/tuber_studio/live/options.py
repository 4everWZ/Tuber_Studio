"""Operator-owned live options and the single optional read per text turn."""

import asyncio
import copy
import inspect
import json
import time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pydantic import Field, StrictBool, field_validator

from ..core.models import LiveReply, LiveSkipDecision, Reply, StrictModel
from ..infra.web_client.fetch import WEB_FETCH_SCHEMA, WebFetchRequest, fetch_excerpt

LOOKUP_TIMEOUT = 2.0
WEATHER_TTL = 600
STATUS_TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {
            "oneOf": [
                {"type": "boolean", "enum": [True]},
                {"type": "string", "enum": ["all", "time", "plugins", "schedule", "music", "gifts", "account"]},
            ]
        }
    },
    "required": ["status"],
    "additionalProperties": False,
}
RECALL_SESSION_TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "recall_session": {
            "type": "string",
            "minLength": 1,
            "maxLength": 120,
        }
    },
    "required": ["recall_session"],
    "additionalProperties": False,
}
SKIP_DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "skip": {"type": "boolean", "enum": [True]},
        "reason": {"type": "string", "minLength": 1, "maxLength": 120},
    },
    "required": ["skip", "reason"],
    "additionalProperties": False,
}


def _inline_json_schema_defs(schema: dict[str, Any]) -> dict[str, Any]:
    """Recursively inline local ``#/$defs/<Name>`` references and drop ``$defs``."""
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        defs = {}

    def _resolve(node: Any, seen: frozenset[str] = frozenset()) -> Any:
        if isinstance(node, list):
            return [_resolve(item, seen) for item in node]
        if not isinstance(node, dict):
            return copy.deepcopy(node)
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref[len("#/$defs/"):]
            if name in defs and name not in seen:
                target = copy.deepcopy(defs[name])
                resolved_target = _resolve(target, seen | {name})
                siblings = {
                    key: _resolve(value, seen)
                    for key, value in node.items()
                    if key != "$ref"
                }
                if isinstance(resolved_target, dict) and siblings:
                    return {**resolved_target, **siblings}
                return resolved_target
        return {
            key: _resolve(value, seen)
            for key, value in node.items()
            if key != "$defs"
        }

    return _resolve(schema)


class WeatherLocation(StrictModel):
    name: str = Field(min_length=1, max_length=60)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class LiveOptions(StrictModel):
    timezone: str | None = Field(default=None, max_length=80)
    web_fetch: StrictBool = False
    weather: WeatherLocation | None = None
    idle: StrictBool = False
    idle_text: str = Field(default="", max_length=120)
    wind_down_timeout_minutes: int = Field(default=0, ge=0, le=240)
    duplex_barge_in_enabled: StrictBool = True
    game_planner_enabled: StrictBool = True
    proactive_commentary_cooldown_seconds: float = Field(default=30.0, ge=0.0, le=3600.0)

    @field_validator("proactive_commentary_cooldown_seconds", mode="before")
    @classmethod
    def validate_cooldown_numeric(cls, value):
        if isinstance(value, bool):
            raise ValueError("主动解说冷却秒数必须为数值")
        return value

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value):
        if value is not None:
            try:
                ZoneInfo(value)
            except (ValueError, ZoneInfoNotFoundError):
                raise ValueError("需要有效的 IANA 时区") from None
        return value


def _format_live_action_candidate(item: dict[str, Any]) -> str:
    label = item.get("label") or item["action"]
    params_schema = item.get("params_schema")
    param_keys = (
        list(params_schema.get("properties", {}).keys())[:6]
        if isinstance(params_schema, dict) and isinstance(params_schema.get("properties"), dict)
        else []
    )
    if param_keys:
        return f"{item['plugin_id']}.{item['action']}({label}; params: {', '.join(param_keys)})"
    return f"{item['plugin_id']}.{item['action']}({label})"


def _prioritize_live_actions(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def _rank(item: dict[str, Any]) -> tuple[int, str, str]:
        category = str(item.get("category") or "")
        active = bool(item.get("plugin_active"))
        if category == "capability":
            tier = 0
        elif active:
            tier = 1
        elif category == "show":
            tier = 2
        else:
            tier = 3
        return (tier, str(item.get("plugin_id") or ""), str(item.get("action") or ""))

    return sorted(actions, key=_rank)


class LiveLookup:
    def __init__(self):
        self.weather_cache = None

    async def weather(self, location):
        key = (location.name, location.latitude, location.longitude)
        if self.weather_cache and self.weather_cache[0] == key and time.monotonic() < self.weather_cache[1]:
            return self.weather_cache[2]
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            async with client.stream(
                "GET",
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": location.latitude,
                    "longitude": location.longitude,
                    "current": "temperature_2m,weather_code",
                },
            ) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=1024):
                    if len(body) + len(chunk) > 8192:
                        raise ValueError("天气响应过大")
                    body.extend(chunk)
        current = json.loads(body)["current"]
        fields = {
            "地点": location.name,
            "数据时间 UTC": str(current["time"])[:25],
            "气温 °C": float(current["temperature_2m"]),
            "天气": weather_description(current["weather_code"]),
            "来源": "Open-Meteo",
        }
        self.weather_cache = key, time.monotonic() + WEATHER_TTL, fields
        return fields

    async def generate(
        self,
        provider,
        messages,
        event_id,
        options,
        *,
        status_reader=None,
        plugin_tools=None,
        session_recall_reader=None,
        available_plugin_actions=None,
        allow_skip: bool = False,
        allow_plugin_intent: bool = False,
    ):
        filtered_actions = [
            dict(item)
            for item in (available_plugin_actions or ())
            if isinstance(item, dict)
            and item.get("supports_live") is True
            and item.get("requires_confirmation") is False
            and item.get("plugin_id")
            and item.get("action")
        ]
        use_plugin_intent = bool(filtered_actions) and (allow_plugin_intent or available_plugin_actions is not None)
        reply_model = LiveReply if use_plugin_intent else Reply
        schema = reply_model.model_json_schema()
        schema["properties"]["reply_to"]["items"] = {"type": "string", "enum": [event_id]}
        schema["properties"]["reply_to"]["maxItems"] = 1
        choices = [schema, STATUS_TOOL_SCHEMA]
        instructions = [
            '需要核对当前时间、插件活动、排班加班、点歌、礼物或账号状态时选 {"status":"all"|"time"|"plugins"|"schedule"|"music"|"gifts"|"account"}（或 {"status":true}）。'
        ]
        if options.web_fetch:
            choices.append(WEB_FETCH_SCHEMA)
            instructions.append('需要看网页原文时选 {"web_fetch":"公开HTTPS网页完整链接"}。')
        if options.weather:
            choices.append({
                "type": "object",
                "properties": {"weather": {"type": "boolean", "enum": [True]}},
                "required": ["weather"],
                "additionalProperties": False,
            })
            instructions.append('需要查设置地点的天气时选 {"weather":true}。')
        if callable(session_recall_reader):
            choices.append(RECALL_SESSION_TOOL_SCHEMA)
            instructions.append('需要回忆本场早期对话、礼物或事件原文时选 {"recall_session":"关键词"}。')
        if use_plugin_intent:
            intent_props = (schema.get("$defs") or {}).get("LivePluginIntent", {}).get("properties", {})
            plugin_ids = sorted({str(item["plugin_id"]) for item in filtered_actions})
            action_names = sorted({str(item["action"]) for item in filtered_actions})
            if "plugin_id" in intent_props and plugin_ids:
                intent_props["plugin_id"]["enum"] = plugin_ids
            if "action" in intent_props and action_names:
                intent_props["action"]["enum"] = action_names
            prioritized = _prioritize_live_actions(filtered_actions)
            candidates = [_format_live_action_candidate(item) for item in prioritized[:24]]
            instructions.append(
                "仅在明确需要顺势触发已启用插件动作时（包含当前尚未开启任何节目时发起首个话题、挑战或投票），"
                "可在回复中附带可选 plugin_intent，候选动作：" + "、".join(candidates) + "。"
            )
        schema = _inline_json_schema_defs(schema)
        choices[0] = schema
        silent_actions = {(item["plugin_id"], item["action"]) for item in filtered_actions if item.get("supports_silent")}
        skip_schema = SKIP_DECISION_SCHEMA
        if silent_actions:
            skip_schema = _inline_json_schema_defs(LiveSkipDecision.model_json_schema())
        if allow_skip:
            choices.append(skip_schema)
            instructions.append(
                "如有需要用 interaction 标记主题和未结事项，pending 指还需要跟进，resolved 仅指本次明确解决的旧问题。"
                "结合当下话题、关系与表达欲判断。对方在和别人说话、仅仅附和时无需插话。留意未答的问题、约定、新发现与情绪变化。"
                '如果当前弹幕无需口播回复（如刷屏或应保持沉默），可选 {"skip":true,"reason":"简短原因"}。'
            )
        if allow_skip and silent_actions:
            instructions.append("无需口播时，可选择 skip=true 并附带支持静默的 plugin_intent，例如实际可用的短音效反应；未完成的动作不能宣称已完成。")
        extra_tools = []
        for item in plugin_tools or ():
            if isinstance(item, dict) and isinstance(item.get("schema"), dict):
                choices.append(item["schema"])
                if item.get("instruction"):
                    instructions.append(str(item["instruction"]))
                extra_tools.append(item)
        config = getattr(provider, "config", None) or {}
        maximum = config.get("max_tokens", 160)
        generate = getattr(provider, "generate_live_json", None) or provider.generate_json
        request = await generate(
            [*messages, {
                "role": "system",
                "content": "直接回复当前弹幕，或先选一项取材。" + "".join(instructions),
            }],
            {"type": "object", "oneOf": choices},
            max_tokens=maximum,
        )
        if isinstance(request, dict) and (
            "status" in request
            or "weather" in request
            or "web_fetch" in request
            or ("recall_session" in request and callable(session_recall_reader))
            or any(
                tool.get("key") and tool["key"] in request
                for tool in extra_tools
            )
        ):
            result = await self._dispatch_tool(
                options,
                request,
                status_reader=status_reader,
                plugin_tools=extra_tools,
                session_recall_reader=session_recall_reader,
            )
            second_schema = {"type": "object", "oneOf": [schema, skip_schema]} if allow_skip else schema
            request = await generate(
                [*messages, {
                    "role": "user",
                    "content": "本轮取材结果："
                    + json.dumps(result, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
                    + "（回复台词用于语音朗读：时间、数字与插件名称请使用自然中文口语表达，"
                    + "避免直接输出如 23:30 冒号时刻、百分比符号或英文插件 ID。）",
                }],
                second_schema,
                max_tokens=maximum,
            )
        if allow_skip and isinstance(request, dict) and request.get("skip") is True:
            decision = LiveSkipDecision.model_validate(request)
            if decision.plugin_intent and (decision.plugin_intent.plugin_id, decision.plugin_intent.action) not in silent_actions:
                raise ValueError("所选动作未获准作为静默反应")
            return decision
        reply = reply_model.model_validate(request)
        if any(reference != event_id for reference in reply.reply_to):
            raise ValueError("模型引用了其他事件")
        return reply

    async def _dispatch_tool(
        self,
        options,
        request,
        *,
        status_reader=None,
        plugin_tools=(),
        session_recall_reader=None,
    ):
        if "status" in request:
            raw_section = request["status"]
            section = "all" if raw_section is True else str(raw_section)
            if callable(status_reader):
                try:
                    res = status_reader(section)
                    if inspect.isawaitable(res):
                        res = await res
                    return res
                except Exception:
                    return {"状态": "读取直播间状态失败"}
            return {"状态": "当前未挂载直播间状态读取器"}
        if "recall_session" in request:
            query = str(request.get("recall_session") or "").strip()
            if callable(session_recall_reader) and query:
                try:
                    async with asyncio.timeout(LOOKUP_TIMEOUT):
                        res = session_recall_reader(query)
                        if inspect.isawaitable(res):
                            res = await res
                        return res
                except Exception:
                    return {"状态": "检索本场历史失败"}
            return {"状态": "当前无本场历史可检索"}
        if "weather" in request or "web_fetch" in request:
            return await self.read(options, request)
        for tool in plugin_tools:
            key = tool.get("key")
            handler = tool.get("handler")
            if key and key in request and callable(handler):
                try:
                    async with asyncio.timeout(LOOKUP_TIMEOUT):
                        res = handler(request)
                        if inspect.isawaitable(res):
                            res = await res
                        return res
                except Exception:
                    return {"状态": "插件工具调用未返回结果"}
        return {"状态": "没有查到本轮所需资料"}

    async def read(self, options, request):
        try:
            async with asyncio.timeout(LOOKUP_TIMEOUT):
                if options.weather and request.keys() == {"weather"} and request["weather"] is True:
                    return await self.weather(options.weather)
                if options.web_fetch:
                    url = WebFetchRequest.model_validate(request).web_fetch
                    result = await fetch_excerpt(url)
                    return {"网页": result["url"], "摘录": result["excerpt"]}
        except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, KeyError, TypeError):
            pass
        return {"状态": "没有查到本轮所需资料"}


def weather_description(code):
    if type(code) is not int:
        raise ValueError("天气编码无效")
    for codes, text in (
        ((0,), "晴"), ((1, 2, 3), "云"), ((45, 48), "雾"),
        ((51, 53, 55, 56, 57), "毛毛雨"), ((61, 63, 65, 66, 67, 80, 81, 82), "雨"),
        ((71, 73, 75, 77, 85, 86), "雪"), ((95, 96, 99), "雷雨"),
    ):
        if code in codes:
            return text
    return "未知"
