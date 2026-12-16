"""Stage-2 Control Plane compiler: domain-sliced schema + snapshot -> validated ControlBatch."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from contextlib import nullcontext
from datetime import date, datetime, timedelta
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
from ...operations import facade as ops_facade
from .registry import ControlRegistry

_SCHEDULE_CUE = re.compile(
    r"(?:今天|今日|今晚|明天|明日|明晚|后天|每天|每日|天天|每周[一二三四五六日天]*)\s*"
    r"(?:上午|早上|凌晨|中午|下午|晚上)?\s*(?:\d{1,2}|[一二两三四五六七八九十]+)\s*[:：点时]"
    r"|\d{1,2}\s*[:：点时]\s*(?:半|[0-5]?\d)?\s*(?:到|至|-|—|~|～)\s*(?:上午|早上|凌晨|中午|下午|晚上)?\s*\d{1,2}\s*[:：点时]"
    r"|(?:运营|刷视频|回私信|探索|inbox).{0,10}(?:\d+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*个?(?:分钟|小时)"
    r"|(?:\d+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*个?(?:分钟|小时).{0,8}(?:视频|运营|私信|探索|直播|停|关)"
    r"|定时|预约|排班|\d+\s*(?:分钟|小时).*直播",
    re.I,
)
_SESSION_CUE = re.compile(
    r"今晚|这场|这次|本场|临时|等会|待会|马上|只开|开播|开始直播"
    r"|停了|停掉|停止.*运营|关闭.*运营|开启.*运营|启动.*运营|开始.*运营|开始运营|自主运营|恢复默认|清除.*覆盖|取消.*覆盖"
)
_PERSISTENT_CUE = re.compile(r"永久|默认|以后都|一直|长期")

_T2_FALLBACK_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"凭据|密钥|api[_ -]?key|token", re.I), "system", "system.provider_credentials"),
    (re.compile(r"网关地址|gateway|base_url", re.I), "system", "system.gateway_endpoint"),
    (re.compile(r"登录.{0,6}[Bb]站|[Bb]站.{0,6}登录|运营账号登录", re.I), "system", "system.bilibili_login"),
    (re.compile(r"号主绑定|绑定号主|解绑号主", re.I), "system", "system.owner_binding"),
    (re.compile(r"清理.{0,6}库|清库|重置.{0,6}库", re.I), "system", "system.database_cleanup"),
    (re.compile(r"记忆总开关|长期记忆.{0,4}开关|(?:开启|关闭|禁用|启用)长期记忆", re.I), "system", "system.memory_master_switch"),
    (re.compile(r"历史引用.{0,4}开关|私聊历史.{0,4}开关|(?:开启|关闭|禁用|启用)历史引用", re.I), "system", "system.history_master_switch"),
    (re.compile(r"自动.{0,3}(?:发评|发主评|主评)|top_level_auto_publish", re.I), "operations", "browsing.top_level_auto_publish"),
    (re.compile(r"自动.{0,3}(?:回复评论|跟帖|回评)|reply_auto_publish", re.I), "operations", "browsing.reply_auto_publish"),
    (re.compile(r"自动.{0,3}(?:点?赞评论|评论点赞)|comment_like_auto_publish", re.I), "operations", "browsing.comment_like_auto_publish"),
    (re.compile(r"自动.{0,3}(?:给视频点赞|视频点赞)|video_like_auto_publish", re.I), "operations", "browsing.video_like_auto_publish"),
    (re.compile(r"自动.{0,3}(?:收藏视频|视频收藏)|video_fav_auto_publish", re.I), "operations", "browsing.video_fav_auto_publish"),
    (re.compile(r"自动.{0,3}(?:给视频投币|视频投币|投币)|video_coin_auto_publish", re.I), "operations", "browsing.video_coin_auto_publish"),
    (re.compile(r"自动.{0,3}点赞动态|dynamic_like_auto_publish", re.I), "operations", "browsing.dynamic_like_auto_publish"),
    (re.compile(r"自动.{0,3}(?:发私信|私信)|auto_send", re.I), "operations", "messages.auto_send"),
    (re.compile(r"自动.{0,3}(?:发动态|发布动态)|dynamics\.auto_publish", re.I), "operations", "dynamics.auto_publish"),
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
    is_cancel_sched = bool(re.search(r"(?:取消|关掉|关闭|停掉|撤掉|删除).{0,10}(?:定时|时间段|每日|每天|排班|计划)", text))
    if _SCHEDULE_CUE.search(text) and not is_cancel_sched:
        return "schedule", "inferred"
    if _PERSISTENT_CUE.search(text) and not _SESSION_CUE.search(text):
        return "persistent", "explicit"
    if _SESSION_CUE.search(text) or is_cancel_sched:
        return "session", "inferred"
    if re.search(r"记[进住下到]|记住|公开记忆|私[有密]?记忆|音色|声线|图库|订阅源|收割|同步", text):
        return "persistent", "inferred"

    try:
        facade = live_facade(runtime)
        if facade.state() in {"live", "paused"}:
            return "session", "inferred"
        ov = facade.active_overrides()
        if isinstance(ov, dict) and ov.get("active"):
            return "session", "inferred"
    except Exception:
        pass
    try:
        browsing = getattr(runtime, "browsing", None)
        if browsing is not None:
            ctrl = ops_facade.control_policy(browsing)
            if isinstance(ctrl, dict) and ctrl.get("enabled"):
                return "session", "inferred"
        facade_factory = getattr(ops_facade, "operations_facade", None)
        if callable(facade_factory):
            ov = facade_factory(runtime).active_overrides()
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


_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_WEEKDAY_CN = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def _parse_cn_num(token: str) -> float | None:
    if not token:
        return None
    if token == "半":
        return 0.5
    if re.fullmatch(r"\d+(?:\.\d+)?", token):
        return float(token)
    if token in _CN_NUM:
        return float(_CN_NUM[token])
    if token.startswith("十") and len(token) == 2 and token[1] in _CN_NUM:
        return float(10 + _CN_NUM[token[1]])
    return None


def _parse_hhmm(hour_tok: str, min_tok: str | None, *, pm_hint: bool) -> str | None:
    h_val = _parse_cn_num(hour_tok)
    if h_val is None or h_val != int(h_val):
        return None
    hour = int(h_val)
    minute = 30 if min_tok == "半" else int(min_tok or 0)
    if pm_hint and 1 <= hour <= 11:
        hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


def _parse_operation_schedule_cue(
    message: str,
    *,
    scope_discovery: bool,
    scope_inbox: bool,
    now_dt: datetime | None = None,
    timezone: str = "Asia/Taipei",
) -> dict[str, Any] | None:
    now_dt = now_dt or datetime.now()
    text = message.strip()
    win = re.search(
        r"(?:(今天|今日|今晚|明天|明日|明晚|后天|每天|每日|天天|每周[一二三四五六日天]+)\s*)?"
        r"(?:(上午|早上|凌晨|中午|下午|晚上|今晚|明晚)\s*)?"
        r"(\d{1,2}|[一二两三四五六七八九十]+)\s*(?:[:：]|([点时])\s*(半|[0-5]?\d)?)?"
        r"(?:(\d{2}))?\s*(?:到|至|\-|—|~|～)\s*"
        r"(?:(上午|早上|凌晨|中午|下午|晚上)\s*)?"
        r"(\d{1,2}|[一二两三四五六七八九十]+)\s*(?:[:：]|([点时])\s*(半|[0-5]?\d)?)?"
        r"(?:(\d{2}))?",
        text,
    )
    if win and (any(sep in win.group(0) for sep in (":", "：")) or (win.group(4) and win.group(9))):
        g_day, g_s_ampm, g_sh, g_s_unit, g_sm_word, g_sm_colon, g_e_ampm, g_eh, g_e_unit, g_em_word, g_em_colon = win.groups()
        s_pm = bool((g_s_ampm or g_day or "") in {"下午", "晚上", "今晚", "明晚"})
        e_pm = bool((g_e_ampm or g_s_ampm or g_day or "") in {"下午", "晚上", "今晚", "明晚"})
        sm = g_sm_colon if (g_sm_colon is not None and not g_s_unit) else g_sm_word
        em = g_em_colon if (g_em_colon is not None and not g_e_unit) else g_em_word
        start_time = _parse_hhmm(g_sh, sm, pm_hint=s_pm)
        end_time = _parse_hhmm(g_eh, em, pm_hint=e_pm)
        if start_time and end_time:
            sh = int(start_time.split(":")[0])
            eh = int(end_time.split(":")[0])
            if e_pm and g_e_ampm != "中午" and eh == 12 and sh >= 18:
                end_time = f"00:{end_time.split(':')[1]}"
            if start_time != end_time:
                is_daily = bool(
                    (g_day and g_day.startswith(("每", "天")))
                    or re.search(r"每[天日]|天天|每周", text)
                )
                weekdays = sorted({_WEEKDAY_CN[ch] for ch in re.findall(r"(?:每周|周)([一二三四五六日天])", text)})
                if is_daily:
                    return {
                        "kind": "daily_window",
                        "start_time": start_time,
                        "end_time": end_time,
                        "weekdays": weekdays,
                        "timezone": timezone,
                        "scope_discovery": scope_discovery,
                        "scope_inbox": scope_inbox,
                        "label": "对话每日定时运营",
                    }
                day_offset = 1 if (g_day in {"明天", "明日", "明晚"} or re.search(r"明天|明日|明晚", text)) else (
                    2 if (g_day == "后天" or "后天" in text) else 0
                )
                target_date = now_dt.date() + timedelta(days=day_offset)
                if m_date := re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text):
                    try:
                        target_date = datetime.strptime(m_date.group(1), "%Y-%m-%d").date()
                    except ValueError:
                        pass
                elif day_offset == 0 and end_time <= now_dt.strftime("%H:%M") and start_time <= end_time:
                    target_date += timedelta(days=1)
                end_date = target_date + timedelta(days=1 if end_time < start_time else 0)
                return {
                    "kind": "once_window",
                    "start_local": f"{target_date.isoformat()} {start_time}",
                    "end_local": f"{end_date.isoformat()} {end_time}",
                    "timezone": timezone,
                    "scope_discovery": scope_discovery,
                    "scope_inbox": scope_inbox,
                    "label": "对话定时自主运营",
                }

    minutes: int | None = None
    if half := re.search(r"(\d+|[一二两三四五六七八九十]+)\s*个半\s*小时", text):
        whole = _parse_cn_num(half.group(1))
        if whole is not None:
            minutes = int(round((whole + 0.5) * 60))
    elif hrs := re.search(r"(\d+(?:\.\d+)?|半|[一二两三四五六七八九十]+)\s*个?小时", text):
        val = _parse_cn_num(hrs.group(1))
        if val is not None:
            minutes = int(round(val * 60))
    elif mins := re.search(r"(\d+|[一二两三四五六七八九十]+)\s*分钟", text):
        val = _parse_cn_num(mins.group(1))
        if val is not None:
            minutes = int(round(val))
    if minutes is not None and 1 <= minutes <= 1440:
        return {
            "kind": "duration",
            "duration_minutes": minutes,
            "timezone": timezone,
            "scope_discovery": scope_discovery,
            "scope_inbox": scope_inbox,
            "label": f"对话定时自主运营 {minutes} 分钟",
        }
    return None


def _build_ops_schedule_payload_from_spec(
    spec: dict[str, Any],
    *,
    scope_discovery: bool,
    scope_inbox: bool,
    now_dt: datetime,
    timezone: str,
) -> dict[str, Any] | None:
    kind = spec.get("kind") or (
        "duration"
        if spec.get("duration_minutes") is not None
        else ("daily_window" if spec.get("start_time") and spec.get("end_time") else None)
    )
    if kind is None:
        return None
    payload: dict[str, Any] = {
        "kind": kind,
        "timezone": timezone,
        "scope_discovery": bool(spec.get("scope_discovery", scope_discovery)),
        "scope_inbox": bool(spec.get("scope_inbox", scope_inbox)),
    }
    if spec.get("label"):
        payload["label"] = str(spec["label"])
    if kind == "duration":
        mins = spec.get("duration_minutes")
        if mins is None:
            return None
        payload["duration_minutes"] = int(mins)
        payload.setdefault("label", f"对话定时自主运营 {int(mins)} 分钟")
    elif kind == "once_window":
        st = spec.get("start_time")
        et = spec.get("end_time")
        if spec.get("start_local") and spec.get("end_local"):
            payload["start_local"] = spec["start_local"]
            payload["end_local"] = spec["end_local"]
        elif st and et:
            raw_date = spec.get("local_date")
            if isinstance(raw_date, str) and raw_date:
                target_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
            else:
                target_date = now_dt.date()
                if et <= now_dt.strftime("%H:%M") and st <= et:
                    target_date += timedelta(days=1)
            end_date = target_date + timedelta(days=1 if et < st else 0)
            payload["start_local"] = f"{target_date.isoformat()} {st}"
            payload["end_local"] = f"{end_date.isoformat()} {et}"
        else:
            return None
        payload.setdefault("label", "对话定时自主运营")
    elif kind == "daily_window":
        st = spec.get("start_time")
        et = spec.get("end_time")
        if not st or not et:
            return None
        payload["start_time"] = st
        payload["end_time"] = et
        payload["weekdays"] = list(spec.get("weekdays") or [])
        payload.setdefault("label", "对话每日定时运营")
    return payload


def _compile_operations_fallback(
    runtime: Any,
    registry: ControlRegistry,
    *,
    scope: ControlScope,
    message: str,
    context: dict[str, Any] | None,
) -> tuple[list[ControlOp], dict[str, Any] | None]:
    ops: list[ControlOp] = []
    schedule_ref: dict[str, Any] | None = None
    text = message.strip()

    def has_spec(target: str) -> bool:
        return registry.spec_for("operations", target) is not None

    if re.search(r"恢复默认|清除.*覆盖|取消.*覆盖", text) and has_spec("overrides.clear"):
        ops.append(ControlOp(domain="operations", target="overrides.clear", value=True))

    if re.search(r"(?:取消|关掉|关闭|停掉|撤掉|删除).{0,10}(?:定时|时间段|每日|每天|排班|计划)", text) and has_spec("schedules.cancel"):
        sched_id = (context or {}).get("schedule_id")
        ops.append(
            ControlOp(
                domain="operations",
                target="schedules.cancel",
                value=sched_id or None,
                params={"schedule_id": sched_id} if sched_id else {},
            )
        )
        return ops, None

    is_stop = bool(re.search(r"(?:把|将)?(?:自主)?运营(?:停了|停掉|停止|关闭|关掉)|停止(?:自主)?运营|停一下运营", text))
    if is_stop and has_spec("automation.stop"):
        ops.append(ControlOp(domain="operations", target="automation.stop", value=True))
        return ops, None

    # Pipeline toggles
    disc_val: bool | None = None
    inbox_val: bool | None = None
    if re.search(r"只开\s*(?:inbox|私信|消息响应)|只回私信", text, re.I):
        inbox_val = True
        disc_val = False
    elif re.search(r"只开(?:主动)?(?:探索|刷视频)|只刷视频", text, re.I):
        disc_val = True
        inbox_val = False

    if re.search(r"不开(?:主动)?(?:刷视频|探索)|关[闭掉]?(?:主动)?(?:刷视频|探索)|停掉(?:主动)?(?:刷视频|探索)", text):
        disc_val = False
    elif re.search(r"开(?:启|通)?(?:主动)?(?:刷视频|探索)|打开(?:主动)?(?:刷视频|探索)", text) and disc_val is None:
        disc_val = True

    if re.search(r"不开\s*inbox|关[闭掉]?\s*inbox|不开私信|不回私信|关[闭掉]?私信", text, re.I):
        inbox_val = False
    elif re.search(r"(?:只?开(?:启|通)?|打开)\s*inbox|(?:只?开(?:启|通)?|打开)私信|回私信", text, re.I) and inbox_val is None:
        inbox_val = True

    if inbox_val is not None and has_spec("pipelines.inbox_enabled"):
        ops.append(ControlOp(domain="operations", target="pipelines.inbox_enabled", value=inbox_val))
    if disc_val is not None and has_spec("pipelines.discovery_enabled"):
        ops.append(ControlOp(domain="operations", target="pipelines.discovery_enabled", value=disc_val))

    # Quotas
    if (m_hr := re.search(r"每小时最多发?\s*(\d+)\s*条", text)) and has_spec("quotas.max_per_hour"):
        ops.append(ControlOp(domain="operations", target="quotas.max_per_hour", value=int(m_hr.group(1))))
    if (m_day := re.search(r"(?:每天最多发?|每日(?:上限|最多))\s*(\d+)\s*条?", text)) and has_spec("quotas.max_per_day"):
        ops.append(ControlOp(domain="operations", target="quotas.max_per_day", value=int(m_day.group(1))))
    if (m_res := re.search(r"(?:直接互动)?预留\s*(\d+)\s*条?", text)) and has_spec("quotas.direct_quota_reserve"):
        ops.append(ControlOp(domain="operations", target="quotas.direct_quota_reserve", value=int(m_res.group(1))))
    if (m_cd := re.search(r"(?:冷却|间隔)\s*(\d+)\s*秒", text)) and has_spec("quotas.recipient_cooldown_seconds"):
        ops.append(ControlOp(domain="operations", target="quotas.recipient_cooldown_seconds", value=int(m_cd.group(1))))

    # Comment transport
    if re.search(r"browser_ui|浏览器发评|网页发评", text, re.I) and has_spec("channels.comment_transport"):
        ops.append(ControlOp(domain="operations", target="channels.comment_transport", value="browser_ui"))
    elif re.search(r"http_api|接口发评|api\s*发评", text, re.I) and has_spec("channels.comment_transport"):
        ops.append(ControlOp(domain="operations", target="channels.comment_transport", value="http_api"))

    # Schedule or start
    if scope == "schedule" and has_spec("schedules.create"):
        browsing = getattr(runtime, "browsing", None)
        tz = ops_facade.business_timezone(browsing) if browsing is not None else "Asia/Taipei"
        raw_now = (context or {}).get("now_iso")
        now_dt = datetime.fromisoformat(raw_now) if isinstance(raw_now, str) and raw_now else datetime.now()
        sched_spec = (context or {}).get("operation_schedule")
        scope_disc = disc_val if disc_val is not None else True
        scope_inb = inbox_val if inbox_val is not None else True
        sched_payload = None
        if isinstance(sched_spec, dict) and sched_spec.get("operation", "create") == "create":
            sched_payload = _build_ops_schedule_payload_from_spec(
                sched_spec,
                scope_discovery=scope_disc,
                scope_inbox=scope_inb,
                now_dt=now_dt,
                timezone=tz,
            )
        if sched_payload is None:
            sched_payload = _parse_operation_schedule_cue(
                text,
                scope_discovery=scope_disc,
                scope_inbox=scope_inb,
                now_dt=now_dt,
                timezone=tz,
            )
        if sched_payload is not None:
            schedule_ref = sched_payload
            ops.append(ControlOp(domain="operations", target="schedules.create", value=sched_payload))
    elif (
        (context or {}).get("force_start_operations")
        or re.search(r"开启(?:自主)?运营|启动(?:自主)?运营|开始(?:自主)?运营|打开(?:自主)?运营|开始运营", text)
    ) and has_spec("automation.start"):
        ops.append(ControlOp(domain="operations", target="automation.start", value=True))

    return ops, schedule_ref


def _extract_memory_candidate_from_context(
    message: str,
    context: dict[str, Any] | None,
) -> str:
    quoted = re.findall(r"「([^」]+)」|“([^”]+)”", message)
    if quoted:
        left, right = quoted[0]
        candidate = (left or right).strip()
        if candidate:
            return candidate

    dialogue = (context or {}).get("recent_dialogue") or ()
    if dialogue and re.search(r"刚才|那[条件句段]|上[一]?[条件句段]|刚刚", message):
        topic_match = re.search(r"关于(.+?)(?:的(?:攻略|内容|事|消息|话|记录)|记[进住下到]|存[进入])", message)
        keywords: list[str] = []
        if topic_match:
            raw_topic = topic_match.group(1).strip()
            keywords = [tok for tok in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_]{2,}", raw_topic) if tok]
            if not keywords and raw_topic:
                keywords = [raw_topic]
        best_match = ""
        for item in reversed(list(dialogue)):
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            if not keywords:
                return content
            if any(kw in content for kw in keywords):
                return content
            # Fallback to partial 2-char overlap if compound phrase wasn't matched whole
            if not best_match and any(kw[i : i + 2] in content for kw in keywords for i in range(max(1, len(kw) - 1))):
                best_match = content
        if best_match:
            return best_match

    cleaned = re.sub(
        r"^(?:请|麻烦|帮我)?(?:把|将)?(?:刚才那条|那条|这条|刚才的)?(?:关于)?",
        "",
        message.strip(),
    )
    cleaned = re.sub(
        r"(?:记[进住下到]|保存[到进]?|写入|存[进入]?)(?:我的)?(?:公开|私有|私密|长期)?记忆(?:里|中)?[。！!]*$",
        "",
        cleaned,
    ).strip()
    return cleaned or message.strip()


def _compile_persona_fallback(
    runtime: Any,
    registry: ControlRegistry,
    *,
    scope: ControlScope,
    message: str,
    context: dict[str, Any] | None,
    has_other_domains: bool = False,
) -> list[ControlOp]:
    ops: list[ControlOp] = []
    text = message.strip()

    def has_spec(target: str) -> bool:
        return registry.spec_for("persona", target) is not None

    if not has_other_domains and re.search(r"恢复默认|清除.*覆盖|取消.*覆盖", text) and has_spec("overrides.clear") and scope == "session":
        ops.append(ControlOp(domain="persona", target="overrides.clear", value=True))
        return ops

    if has_spec("scene_mode"):
        if re.search(r"深夜电台|电台模式|\bradio\b", text, re.I):
            ops.append(ControlOp(domain="persona", target="scene_mode", value="radio"))
        elif re.search(r"开黑模式|开黑|切(?:到|回)\s*(?:game|gaming)\b|(?:game|gaming)\s*模式|\bgaming\b", text, re.I):
            ops.append(ControlOp(domain="persona", target="scene_mode", value="game"))
        elif re.search(
            r"(?:协作|工作|干活)模式|协作干活|切(?:到|回)\s*(?:工作|干活|work)\b|"
            r"(?:场景|scene_mode).{0,6}\bwork\b",
            text,
            re.I,
        ):
            ops.append(ControlOp(domain="persona", target="scene_mode", value="work"))
        elif re.search(
            r"闲聊模式|日常模式|切(?:到|回)\s*(?:日常|闲聊|chat|daily|casual)\b|"
            r"(?:chat|daily|casual)\s*模式|(?:场景|scene_mode).{0,6}\b(?:chat|daily|casual)\b|\b(?:daily|casual)\b",
            text,
            re.I,
        ):
            ops.append(ControlOp(domain="persona", target="scene_mode", value="chat"))

    if has_spec("observer.enabled"):
        if re.search(r"(?:关闭|停用|禁用|关掉).{0,6}(?:中立)?(?:语义)?观察器", text):
            ops.append(ControlOp(domain="persona", target="observer.enabled", value=False))
        elif re.search(r"(?:开启|打开|启用).{0,6}(?:中立)?(?:语义)?观察器", text):
            ops.append(ControlOp(domain="persona", target="observer.enabled", value=True))

    if has_spec("pets.enabled"):
        if re.search(r"(?:隐藏|关[闭掉]|收起|藏起).{0,4}宠物|不显示宠物", text):
            ops.append(ControlOp(domain="persona", target="pets.enabled", value=False))
        elif re.search(r"(?:显示|打开|开启|展示).{0,4}宠物", text):
            ops.append(ControlOp(domain="persona", target="pets.enabled", value=True))

    if has_spec("pets.selected_asset_id"):
        if re.search(r"恢复默认(?:宠物)?形象|默认宠物形象", text):
            ops.append(ControlOp(domain="persona", target="pets.selected_asset_id", value=None))

    if has_spec("voice.profile"):
        if m_voice := re.search(r"(?:切换|换成|改用|使用).{0,6}(?:音色|声线)[:：\s]*([A-Za-z0-9_-]+)", text, re.I):
            ops.append(ControlOp(domain="persona", target="voice.profile", value=m_voice.group(1)))
        elif re.search(r"音色|声线", text):
            settings = getattr(runtime, "settings", None)
            voices_fn = getattr(settings, "voices", None)
            if callable(voices_fn):
                try:
                    for item in voices_fn():
                        if isinstance(item, dict):
                            vid = str(item.get("id") or "")
                            vname = str(item.get("name") or "")
                            if (vid and vid in text) or (vname and vname in text):
                                ops.append(ControlOp(domain="persona", target="voice.profile", value=vid))
                                break
                except Exception:
                    pass

    if re.search(r"公开记忆", text):
        content = _extract_memory_candidate_from_context(text, context)
        if re.search(r"更新|修改|更正|改[成为]", text) and has_spec("memory.public.update"):
            ops.append(ControlOp(domain="persona", target="memory.public.update", value=content))
        elif has_spec("memory.public.save"):
            ops.append(ControlOp(domain="persona", target="memory.public.save", value=content))
    elif re.search(r"(?:记[进住下到]|记住|保存|写入|更新|修改|更正|忘记|忘掉|删除).{0,10}(?:私有|私密|号主)?记忆", text):
        content = _extract_memory_candidate_from_context(text, context)
        if re.search(r"忘记|忘掉|删除|删掉", text) and has_spec("memory.owner.delete"):
            ops.append(ControlOp(domain="persona", target="memory.owner.delete", value=content))
        elif re.search(r"更新|修改|更正", text) and has_spec("memory.owner.update"):
            ops.append(ControlOp(domain="persona", target="memory.owner.update", value=content))
        elif has_spec("memory.owner.save"):
            ops.append(ControlOp(domain="persona", target="memory.owner.save", value=content))

    if has_spec("memes.harvester.comment_harvest_enabled"):
        if re.search(r"(?:关闭|停用|不开)评论.{0,4}(?:收图|收割|采集)", text):
            ops.append(ControlOp(domain="persona", target="memes.harvester.comment_harvest_enabled", value=False))
        elif re.search(r"(?:开启|打开|启用)评论.{0,4}(?:收图|收割|采集)", text):
            ops.append(ControlOp(domain="persona", target="memes.harvester.comment_harvest_enabled", value=True))
    if (m_sync_hr := re.search(r"(?:默认)?同步间隔.{0,4}(\d+)\s*小时", text)) and has_spec("memes.harvester.default_sync_interval_hours"):
        ops.append(ControlOp(domain="persona", target="memes.harvester.default_sync_interval_hours", value=int(m_sync_hr.group(1))))
    if (m_mib := re.search(r"待审箱.{0,6}(?:上限|容量).{0,4}(\d+)\s*(?:MiB|MB|M)", text, re.I)) and has_spec("memes.harvester.meme_inbox_limit_mib"):
        ops.append(ControlOp(domain="persona", target="memes.harvester.meme_inbox_limit_mib", value=int(m_mib.group(1))))
    if (m_cnt := re.search(r"待审箱.{0,6}最多.{0,4}(\d+)\s*张", text)) and has_spec("memes.harvester.meme_inbox_max_items"):
        ops.append(ControlOp(domain="persona", target="memes.harvester.meme_inbox_max_items", value=int(m_cnt.group(1))))
    if re.search(r"(?:同步|刷新).{0,6}(?:表情包|图库|订阅源)", text) and has_spec("memes.sync_sources"):
        ops.append(ControlOp(domain="persona", target="memes.sync_sources", value=True))

    return ops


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
    ops: list[ControlOp] = []
    schedule_ref: dict[str, Any] | None = None

    for pattern, dom, target in _T2_FALLBACK_PATTERNS:
        if dom in domains and pattern.search(message) and registry.spec_for(dom, target):
            ops.append(ControlOp(domain=dom, target=target, value={"requested": True} if dom == "system" else True))  # type: ignore[arg-type]

    if (
        "system" in domains
        and re.search(r"系统健康|健康摘要|系统状态|网关.*健康|配额.*健康|健康度|27[Bb]|模型.*状态", message)
        and registry.spec_for("system", "system.health")
    ):
        ops.append(ControlOp(domain="system", target="system.health", value=None))

    if "operations" in domains:
        ops_ops, ops_sched = _compile_operations_fallback(
            runtime,
            registry,
            scope=scope,
            message=message,
            context=context,
        )
        ops.extend(ops_ops)
        if ops_sched is not None:
            schedule_ref = ops_sched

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

    if "persona" in domains:
        persona_ops = _compile_persona_fallback(
            runtime,
            registry,
            scope=scope,
            message=message,
            context=context,
            has_other_domains=bool({"live", "operations"} & set(domains)),
        )
        ops.extend(persona_ops)

    if not ops:
        raise ControlClarificationNeeded("你想调整哪些具体设置或控制项？可以说一下预设、形象、模式、记忆、开关、配额或时间安排。")

    batch = ControlBatch(
        scope=scope,
        scope_source=scope_source,  # type: ignore[arg-type]
        schedule_ref=schedule_ref,
        optimistic_scope_hash="",
        ops=ops,
    )
    return _finalize_inferred_scope(runtime, registry, batch, domains)


def _finalize_inferred_scope(
    runtime: Any,
    registry: ControlRegistry,
    batch: ControlBatch,
    domains: list[str],
) -> ControlBatch:
    effective_scope = batch.scope
    if batch.scope_source == "inferred" and batch.scope == "session" and batch.ops:
        non_t2_specs = []
        for op in batch.ops:
            spec = registry.spec_for(op.domain, op.target)
            if spec is not None and spec.risk_tier != "T2":
                non_t2_specs.append(spec)
        if non_t2_specs and all(
            "session" not in spec.allowed_scopes and "persistent" in spec.allowed_scopes
            for spec in non_t2_specs
        ):
            effective_scope = "persistent"
    used_domains = sorted({op.domain for op in batch.ops} or set(domains))
    scope_hash = batch.optimistic_scope_hash
    if effective_scope != batch.scope or not scope_hash:
        scope_hash = registry.scope_hash(runtime, used_domains, scope=effective_scope)
    if effective_scope != batch.scope or scope_hash != batch.optimistic_scope_hash:
        return batch.model_copy(update={"scope": effective_scope, "optimistic_scope_hash": scope_hash})
    return batch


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
        if op_dict.get("domain") == "persona" and op_dict.get("target") == "scene_mode" and isinstance(op_dict.get("value"), str):
            raw_mode = op_dict["value"].strip().lower()
            op_dict["value"] = {
                "daily": "chat",
                "casual": "chat",
                "日常": "chat",
                "闲聊": "chat",
                "gaming": "game",
                "开黑": "game",
                "深夜电台": "radio",
                "工作": "work",
                "干活": "work",
            }.get(raw_mode, raw_mode)
        normalized_ops.append(op_dict)
    data["ops"] = normalized_ops
    batch = ControlBatch.model_validate(data)
    return _finalize_inferred_scope(runtime, registry, batch, domains)


def _json_safe(value: Any) -> Any:
    """Recursively convert runtime context objects into JSON-serializable values."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if hasattr(value, "model_dump") and callable(value.model_dump):
        return _json_safe(value.model_dump())
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _json_safe(dataclasses.asdict(value))
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    return str(value)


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
        "2. 涉及『今晚/这场/这次/临时/等会』或当前运行中的临时调整选 scope=session；"
        "涉及未来具体时刻/时间段/时长排班选 scope=schedule，并在 ops 末尾生成 schedule.create（live域）或 schedules.create（operations域）；"
        "仅涉及永久/默认配置或只支持 persistent 的条目（如音色、记忆、图库配置）选 scope=persistent。\n"
        "3. 如含 live 预设（preset=chat_only/karaoke/game），将 preset 放在 ops 前面，再放显式覆盖项。\n"
        "4. 如含 operations 排班（如『今晚 10 点到 12 点只开 inbox，不开主动刷视频，每小时最多 3 条』），"
        "先放 pipelines.inbox_enabled / pipelines.discovery_enabled / quotas.* / channels.* 等覆盖项，再放 schedules.create。\n"
        "5. 如含 persona 控制项：scene_mode（chat 闲聊 / game 开黑 / radio 深夜电台 / work 协作干活；"
        "兼容日常/daily/casual->chat、开黑/gaming->game、工作/干活->work）、"
        "observer.enabled（语义观察器开关）、"
        "voice.profile（音色）、pets.enabled / pets.selected_asset_id（桌面宠物开关与形象）、"
        "memory.owner.*（T0 私有记忆）或 memory.public.*（T1 公开记忆，可结合 context.recent_dialogue 提取原句）、"
        "memes.harvester.* / memes.sync_sources（表情包收割配置与同步）。\n"
        "6. 支持跨多域复合指令：一条指令同时跨越 live + persona + operations + system 时，在同一个 ops 数组中按顺序产出各域操作。\n"
        "7. T2 高风险项（如 system.* 凭据/网关/登录/清库/总开关，或 operations *_auto_publish / auto_send）如果被用户明确提及，"
        "保留对应 target 交由引擎拦截并提示设置页链接。\n"
        "8. 查询系统/网关/配额健康度时生成 system.health（value=null）。\n"
        "9. 若用户意图不明确或找不到匹配 target，ops 返回空数组。"
    )
    user_payload = _json_safe({
        "message": message,
        "scope_hint": scope_hint,
        "inferred_scope": inferred_scope,
        "domains": selected_domains,
        "schema": compact_schema,
        "snapshot": current_snapshot,
        "context": context or {},
    })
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
            return _deterministic_fallback_compile(
                runtime,
                registry,
                domains=selected_domains,
                scope=inferred_scope,
                scope_source=scope_source,
                message=message,
                context=context,
            )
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
        if not isinstance(raw, dict) or "ops" not in raw:
            return _deterministic_fallback_compile(
                runtime,
                registry,
                domains=selected_domains,
                scope=inferred_scope,
                scope_source=scope_source,
                message=message,
                context=context,
            )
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
