"""Operator-owned live options and the single optional read per text turn."""

import asyncio
import inspect
import json
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pydantic import Field, StrictBool, field_validator

from ..core.models import Reply, StrictModel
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

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value):
        if value is not None:
            try:
                ZoneInfo(value)
            except (ValueError, ZoneInfoNotFoundError):
                raise ValueError("需要有效的 IANA 时区") from None
        return value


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
    ):
        schema = Reply.model_json_schema()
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
            or any(
                tool.get("key") and tool["key"] in request
                for tool in extra_tools
            )
        ):
            result = await self._dispatch_tool(options, request, status_reader=status_reader, plugin_tools=extra_tools)
            request = await generate(
                [*messages, {
                    "role": "user",
                    "content": "本轮取材结果："
                    + json.dumps(result, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
                    + "（回复台词用于语音朗读：时间、数字与插件名称请使用自然中文口语表达，"
                    + "避免直接输出如 23:30 冒号时刻、百分比符号或英文插件 ID。）",
                }],
                schema,
                max_tokens=maximum,
            )
        reply = Reply.model_validate(request)
        if any(reference != event_id for reference in reply.reply_to):
            raise ValueError("模型引用了其他事件")
        return reply

    async def _dispatch_tool(self, options, request, *, status_reader=None, plugin_tools=()):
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
