"""Stage-2 Control Plane compiler: domain-sliced schema + snapshot -> validated ControlBatch."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Any

from ...core.control_plane import (
    ControlBatch,
    ControlDomain,
    ControlOp,
    ControlScope,
)
from ...core.identity import without_model_identity
from ...core.store import dump
from ...live.facade import live_facade
from .registry import ControlRegistry

_SCHEDULE_CUE = re.compile(
    r"(?:今天|今日|今晚|明天|明日|明晚|后天|每天|每日|每周[一二三四五六日天]*)\s*"
    r"(?:上午|早上|凌晨|中午|下午|晚上)?\s*(?:\d{1,2}|[一二两三四五六七八九十]+)\s*[:：点时]"
    r"|定时|预约|排班|\d+\s*(?:分钟|小时).*直播"
)
_SESSION_CUE = re.compile(r"今晚|这场|这次|本场|临时|等会|待会|马上|只开|开播|开始直播")
_PERSISTENT_CUE = re.compile(r"永久|默认|以后都|一直|长期")

_T2_FALLBACK_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"凭据|密钥|api[_ -]?key|token", re.I), "system", "system.provider_credentials"),
    (re.compile(r"网关地址|gateway|base_url", re.I), "system", "system.gateway_endpoint"),
    (re.compile(r"登录.{0,6}[Bb]站|[Bb]站.{0,6}登录|运营账号登录", re.I), "system", "system.bilibili_login"),
    (re.compile(r"号主绑定|绑定号主|解绑号主", re.I), "system", "system.owner_binding"),
    (re.compile(r"清理.{0,6}库|清库|重置.{0,6}库", re.I), "system", "system.database_cleanup"),
    (re.compile(r"记忆总开关|长期记忆.{0,4}开关|(?:开启|关闭|禁用|启用)长期记忆", re.I), "system", "system.memory_master_switch"),
    (re.compile(r"历史引用.{0,4}开关|私聊历史.{0,4}开关|(?:开启|关闭|禁用|启用)历史引用", re.I), "system", "system.history_master_switch"),
)


class ControlClarificationNeeded(ValueError):
    """Raised when Stage-2 cannot unambiguously map a message to control ops."""


def _chat_model_provider(runtime: Any) -> Any:
    fn = getattr(runtime, "foreground_chat_llm", None)
    if callable(fn):
        return fn()
    return getattr(runtime, "chat_llm", None) or getattr(runtime, "llm", None)


def _routing_client(runtime: Any) -> Any:
    provider = _chat_model_provider(runtime)
    if not getattr(provider, "uses_model_card", False):
        return None
    tasks = getattr(runtime, "tasks", None)
    get_client = getattr(tasks, "responses_client", None)
    if not callable(get_client):
        return None
    client = get_client()
    if client is None:
        return None
    if getattr(client, "_requires_omni_key", False):
        settings = getattr(runtime, "settings", None)
        if not settings or not settings.provider_key("omni"):
            return None
    return client


def infer_control_scope(
    runtime: Any,
    message: str,
    scope_hint: str = "auto",
) -> tuple[ControlScope, str]:
    """Infer whether a control request targets session, schedule, or persistent Base state."""
    if scope_hint in {"persistent", "session", "schedule"}:
        return scope_hint, "explicit"  # type: ignore[return-value]

    text = message.strip()
    if _SCHEDULE_CUE.search(text):
        return "schedule", "inferred"
    if _PERSISTENT_CUE.search(text) and not _SESSION_CUE.search(text):
        return "persistent", "explicit"
    if _SESSION_CUE.search(text):
        return "session", "inferred"

    try:
        facade = live_facade(runtime)
        if facade.state() in {"live", "paused"}:
            return "session", "inferred"
        ov = facade.active_overrides()
        if isinstance(ov, dict) and ov.get("active"):
            return "session", "inferred"
    except Exception:
        pass
    return "persistent", "inferred"


def _compiler_tool(selected_domains: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "name": "emit_control_batch",
        "description": "输出严格符合域规范的 ControlBatch。只使用提供的 schema 中存在的 domain 和 target。",
        "strict": False,
        "parameters": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["persistent", "session", "schedule"]},
                "scope_source": {"type": "string", "enum": ["explicit", "inferred"]},
                "schedule_ref": {"type": "object"},
                "ops": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "op_id": {"type": "string"},
                            "domain": {"type": "string", "enum": selected_domains},
                            "target": {"type": "string"},
                            "value": {},
                            "params": {"type": "object"},
                        },
                        "required": ["domain", "target"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["scope", "ops"],
            "additionalProperties": False,
        },
    }


def _parse_schedule_time_cue(message: str, now_dt: datetime | None = None) -> dict[str, Any] | None:
    now_dt = now_dt or datetime.now()
    m = re.search(
        r"(今天|今日|今晚|明天|明日|明晚|后天)?\s*(上午|早上|凌晨|中午|下午|晚上)?\s*"
        r"(\d{1,2}|[一二两三四五六七八九十]+)\s*[:：点时]\s*(半|[0-5]?\d)?",
        message,
    )
    if not m:
        return None
    day_word, ampm, hour_tok, min_tok = m.groups()
    cn = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    hour = int(hour_tok) if hour_tok.isdigit() else cn.get(hour_tok)
    if hour is None:
        return None
    minute = 30 if min_tok == "半" else int(min_tok or 0)
    if (ampm in {"下午", "晚上"} or day_word in {"今晚", "明晚"}) and 1 <= hour <= 11:
        hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    day_offset = 1 if day_word in {"明天", "明日", "明晚"} else (2 if day_word == "后天" else 0)
    target_date = now_dt.date() + timedelta(days=day_offset)
    start_dt = datetime(target_date.year, target_date.month, target_date.day, hour, minute)
    end_dt = start_dt + timedelta(hours=2)
    if day_offset == 0 and end_dt <= now_dt:
        start_dt += timedelta(days=1)
        end_dt += timedelta(days=1)
    return {
        "kind": "once_window",
        "start_local": start_dt.strftime("%Y-%m-%d %H:%M"),
        "end_local": end_dt.strftime("%Y-%m-%d %H:%M"),
        "label": "对话预约直播",
    }


def _deterministic_fallback_compile(
    runtime: Any,
    registry: ControlRegistry,
    *,
    domains: list[str],
    scope: ControlScope,
    scope_source: str,
    message: str,
    context: dict[str, Any] | None = None,
) -> ControlBatch:
    del context
    ops: list[ControlOp] = []
    schedule_ref: dict[str, Any] | None = None

    for pattern, dom, target in _T2_FALLBACK_PATTERNS:
        if dom in domains and pattern.search(message) and registry.spec_for(dom, target):
            ops.append(ControlOp(domain=dom, target=target, value={"requested": True}))  # type: ignore[arg-type]

    if "system" in domains and re.search(r"系统健康|健康摘要|系统状态", message) and registry.spec_for("system", "system.health"):
        ops.append(ControlOp(domain="system", target="system.health", value=None))

    if "live" in domains:
        if re.search(r"恢复默认|清除.*覆盖|取消.*覆盖", message) and registry.spec_for("live", "overrides.clear"):
            ops.append(ControlOp(domain="live", target="overrides.clear", value=True))
        if re.search(r"只开\s*chat|纯\s*chat|纯聊天", message, re.I) and registry.spec_for("live", "preset"):
            ops.append(ControlOp(domain="live", target="preset", value="chat_only"))
        elif re.search(r"歌回|只唱歌|点歌场", message) and registry.spec_for("live", "preset"):
            ops.append(ControlOp(domain="live", target="preset", value="karaoke"))
        elif re.search(r"游戏场|只玩游戏", message) and registry.spec_for("live", "preset"):
            ops.append(ControlOp(domain="live", target="preset", value="game"))

        if re.search(r"[qQ]\s*版", message) and registry.spec_for("live", "scene.oc_variant"):
            ops.append(ControlOp(domain="live", target="scene.oc_variant", value="q"))
        elif re.search(r"成熟版|成女版", message) and registry.spec_for("live", "scene.oc_variant"):
            ops.append(ControlOp(domain="live", target="scene.oc_variant", value="mature"))

        if re.search(r"(?:关[掉闭]|不开|停掉).{0,6}点歌", message) and registry.spec_for("live", "music.enabled"):
            ops.append(ControlOp(domain="live", target="music.enabled", value=False))
        elif re.search(r"(?:开[启放]|打开).{0,6}点歌", message) and registry.spec_for("live", "music.enabled"):
            ops.append(ControlOp(domain="live", target="music.enabled", value=True))

        if re.search(r"(?:关[掉闭]|不开|停掉).{0,6}海龟汤", message) and registry.spec_for("live", "interactive_rules.turtle_soup.enabled"):
            ops.append(ControlOp(domain="live", target="interactive_rules.turtle_soup.enabled", value=False))
        elif re.search(r"(?:开[启放]|打开).{0,6}海龟汤", message) and registry.spec_for("live", "interactive_rules.turtle_soup.enabled"):
            ops.append(ControlOp(domain="live", target="interactive_rules.turtle_soup.enabled", value=True))

        if re.search(r"(?:关[掉闭]|不开|停掉).{0,6}你画我猜", message) and registry.spec_for("live", "interactive_rules.draw_and_guess.enabled"):
            ops.append(ControlOp(domain="live", target="interactive_rules.draw_and_guess.enabled", value=False))
        elif re.search(r"(?:开[启放]|打开).{0,6}你画我猜", message) and registry.spec_for("live", "interactive_rules.draw_and_guess.enabled"):
            ops.append(ControlOp(domain="live", target="interactive_rules.draw_and_guess.enabled", value=True))

        if scope == "schedule" and registry.spec_for("live", "schedule.create"):
            sched = _parse_schedule_time_cue(message)
            if sched is not None:
                schedule_ref = sched
                ops.append(ControlOp(domain="live", target="schedule.create", value=sched))
        elif scope == "session" and re.search(r"开始直播|开播|今晚直播|这场直播|这次直播", message):
            try:
                is_stopped = live_facade(runtime).state() == "stopped"
            except Exception:
                is_stopped = True
            if is_stopped and registry.spec_for("live", "session.start"):
                ops.append(ControlOp(domain="live", target="session.start", value=True))

    if not ops:
        raise ControlClarificationNeeded("你想调整哪些具体设置或控制项？可以说一下预设、形象、开关或时间安排。")

    scope_hash = registry.scope_hash(runtime, domains, scope=scope)
    return ControlBatch(
        scope=scope,
        scope_source=scope_source,  # type: ignore[arg-type]
        schedule_ref=schedule_ref,
        optimistic_scope_hash=scope_hash,
        ops=ops,
    )


def _normalize_compiled_batch(
    raw: dict[str, Any],
    *,
    registry: ControlRegistry,
    runtime: Any,
    domains: list[str],
    default_scope: ControlScope,
    default_scope_source: str,
) -> ControlBatch:
    data = dict(raw)
    data.setdefault("scope", default_scope)
    data.setdefault("scope_source", default_scope_source)
    ops_in = data.get("ops") or []
    normalized_ops: list[dict[str, Any]] = []
    for item in ops_in:
        if not isinstance(item, dict):
            continue
        op_dict = dict(item)
        if not op_dict.get("op_id"):
            op_dict.pop("op_id", None)
        normalized_ops.append(op_dict)
    data["ops"] = normalized_ops
    if not data.get("optimistic_scope_hash"):
        used_domains = sorted({op["domain"] for op in normalized_ops if "domain" in op} or set(domains))
        data["optimistic_scope_hash"] = registry.scope_hash(runtime, used_domains, scope=data["scope"])
    return ControlBatch.model_validate(data)


async def compile_control_batch(
    runtime: Any,
    registry: ControlRegistry,
    *,
    domains: list[ControlDomain | str],
    scope_hint: str = "auto",
    message: str,
    context: dict[str, Any] | None = None,
) -> ControlBatch:
    """Compile natural language control request into a strictly validated ControlBatch."""
    selected_domains = [d for d in dict.fromkeys(str(x) for x in domains) if registry.has_domain(d)]
    if not selected_domains:
        selected_domains = [d for d in ("live",) if registry.has_domain(d)] or list(registry.domains()[:1])

    inferred_scope, scope_source = infer_control_scope(runtime, message, scope_hint)
    compact_schema = registry.domain_schema(selected_domains)
    current_snapshot = registry.snapshot(runtime, selected_domains, scope=inferred_scope)
    scope_hash = registry.scope_hash(runtime, selected_domains, scope=inferred_scope)

    system_prompt = (
        "你是控制面 Stage-2 编译器。严格依据提供的 domain schema 与当前快照，将用户指令编译为 ControlBatch。\n"
        "规则：\n"
        "1. 只能使用 schema 中已声明的 domain 和 target，严禁编造字段名。\n"
        "2. 涉及『今晚/这场/这次/临时/等会』或当前正在直播的场次调整选 scope=session；"
        "涉及未来具体时刻/预约排班选 scope=schedule 并生成 schedule.create 动作；明确永久/默认配置选 scope=persistent。\n"
        "3. 如含预设（如 preset=chat_only/karaoke/game），将 preset 放在 ops 前面，再放显式覆盖项（如 scene.oc_variant、music.enabled）。\n"
        "4. T2 高风险项如果被用户明确提及，保留对应 system.* target，交由引擎拦截并提示设置页链接。\n"
        "5. 若用户意图不明确或找不到匹配 target，ops 返回空数组。"
    )
    user_payload = {
        "message": message,
        "scope_hint": scope_hint,
        "inferred_scope": inferred_scope,
        "domains": selected_domains,
        "schema": compact_schema,
        "snapshot": current_snapshot,
        "context": context or {},
    }
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": dump(user_payload)},
    ]

    client = _routing_client(runtime)
    if client is not None:
        tool = _compiler_tool(selected_domains)
        slot = getattr(runtime, "chat_routing_generation", nullcontext)
        async with slot(), asyncio.timeout(45):
            with without_model_identity():
                reply = await client(
                    input=messages,
                    tools=[tool],
                    tool_choice="required",
                    parallel_tool_calls=False,
                    max_output_tokens=1024,
                    store=False,
                    thinking=True,
                    thinking_budget_tokens=160,
                    temperature=0.0,
                )
        calls = getattr(reply, "calls", None) or ()
        if len(calls) != 1 or calls[0].name != "emit_control_batch":
            raise ControlClarificationNeeded("没能解析出明确的控制指令，请再具体说明要调整哪些设置。")
        raw_args = calls[0].arguments
        if isinstance(raw_args, str):
            raw_args = json.loads(raw_args)
        batch = _normalize_compiled_batch(
            raw_args,
            registry=registry,
            runtime=runtime,
            domains=selected_domains,
            default_scope=inferred_scope,
            default_scope_source=scope_source,
        )
        if not batch.optimistic_scope_hash:
            batch = batch.model_copy(update={"optimistic_scope_hash": scope_hash})
        if not batch.ops:
            raise ControlClarificationNeeded("没有匹配到可执行的控制项，请说明具体的预设或设置名称。")
        return batch

    provider = _chat_model_provider(runtime)
    gen_assistant = getattr(provider, "generate_assistant_json", None)
    if callable(gen_assistant):
        schema = _compiler_tool(selected_domains)["parameters"] | {"title": "ControlBatch"}
        raw = await gen_assistant(messages, schema, max_tokens=1024, on_content=None, on_stage=None)
        batch = _normalize_compiled_batch(
            raw,
            registry=registry,
            runtime=runtime,
            domains=selected_domains,
            default_scope=inferred_scope,
            default_scope_source=scope_source,
        )
        if not batch.ops:
            raise ControlClarificationNeeded("没有匹配到可执行的控制项，请说明具体的预设或设置名称。")
        return batch

    return _deterministic_fallback_compile(
        runtime,
        registry,
        domains=selected_domains,
        scope=inferred_scope,
        scope_source=scope_source,
        message=message,
        context=context,
    )
