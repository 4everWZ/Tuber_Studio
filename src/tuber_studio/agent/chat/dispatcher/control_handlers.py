"""Control Plane dispatch, confirmation, refresh, undo, and catalog/override helpers."""

from __future__ import annotations

import inspect
import json
import re
import time
from typing import Any
from uuid import uuid4

from fastapi import HTTPException

from ....core.control_plane import (
    ControlBatch,
    ControlDiffItem,
    ControlExecutionReceipt,
    ControlOp,
    ControlPlanPreview,
    ControlScope,
    flatten_dotted_dict,
)
from ....core.store import dump
from ....live.facade import live_facade
from ....operations.facade import browsing_status, list_operation_schedules
from ...control import ControlClarificationNeeded, ControlConflictError, compile_control_batch
from ...control.schedule_payload import bind_creation, schedule_changes
from ..lookup import operator_facts
from ..sse_events import calm_constraint_message

_SYSTEM_CUE = re.compile(
    r"系统健康|健康摘要|系统状态|网关.*健康|配额.*健康|健康度|27[Bb]|模型.*状态|部署模式|"
    r"凭据|密钥|api[_ -]?key|网关|登录|号主绑定|清库|清理.{0,4}库|记忆总开关|历史引用.{0,4}开关",
    re.I,
)
_HEALTH_QUERY_CUE = re.compile(r"系统健康|健康摘要|系统状态|网关.*健康|配额.*健康|健康度|模型.*状态", re.I)
_OPERATIONS_CUE = re.compile(
    r"自主运营|刷视频|探索|discovery|inbox|私信|回私信|发评|主评|跟帖|点赞|收藏|动态|"
    r"发评方式|comment_transport|每小时最多|每天最多|配额|预留|冷却|"
    r"自动.{0,3}(?:发评|发主评|主评|回复评论|跟帖|回评|点赞|收藏|发私信|私信|发动态|发布)|"
    r"auto_publish|auto_send|(?:把|将)?(?:自主)?运营(?:停了|停掉|停止|关闭|关掉)|停止(?:自主)?运营",
    re.I,
)
_LIVE_CUE = re.compile(
    r"直播|开播|下播|收尾|wind[_ -]?down|winding_down|任务结束.{0,6}下播|播完.{0,6}下播|"
    r"preset|chat|歌回|点歌|海龟汤|你画我猜|吐槽|Q\s*版|成熟版|直播形象|立绘|画布|节目单|"
    r"插件|plugins?|组合|轮换|rotation|互斥|冲突|独占|mutex|"
    r"礼物|投喂|打赏|gifts?|礼物语义|礼物目录|礼物规则",
    re.I,
)
_PERSONA_CUE = re.compile(
    r"电台|深夜电台|开黑|闲聊模式|日常模式|(?:工作|干活|协作)模式|协作干活|"
    r"切(?:到|回)\s*(?:工作|干活|闲聊|日常|开黑|电台|chat|game|radio|work|daily|casual|gaming)\b|"
    r"(?:chat|game|radio|work|daily|casual|gaming)\s*模式|场景模式|scene_mode|"
    r"观察器|observer_enabled|observer\.enabled|"
    r"音色|声线|voice|宠物|桌面宠物|换个.*表情|默认形象|pets?|"
    r"公开记忆|私[有密]?记忆|记[进住下到].{0,8}记忆|记住|忘[记掉]|"
    r"图库|表情包|待审箱|订阅源|评论.{0,4}收[图割]|同步间隔|harvester",
    re.I,
)
_SCOPE_LABELS = {"session": "仅本次有效", "persistent": "永久设置", "schedule": "排班预设"}


def _matches_dynamic_live_plugin(message: str, runtime: Any) -> bool:
    """Match registered live plugin names/IDs from live_facade(runtime) against the message."""
    if runtime is None or not message:
        return False
    try:
        facade = live_facade(runtime)
    except Exception:
        return False
    groups: list[Any] = []
    for name in ("list_plugins", "available_chat_games"):
        fn = getattr(facade, name, None)
        if callable(fn):
            try:
                groups.extend(fn() or ())
            except Exception:
                pass
    try:
        groups.extend((facade.game_status() or {}).get("available_games") or ())
    except Exception:
        pass
    msg_cf = message.casefold()
    tokens: set[str] = set()
    for item in groups:
        if not isinstance(item, dict):
            continue
        manifest = item.get("manifest") if isinstance(item.get("manifest"), dict) else {}
        for src in (item, manifest):
            for k in ("id", "name", "display_name"):
                if val := str(src.get(k) or "").strip():
                    tokens.add(val)
    return any(
        (re.search(rf"(?<![a-z0-9_]){re.escape(t)}(?![a-z0-9_])", message, re.I)
         if t.isascii() and len(t) < 4 else t.casefold() in msg_cf)
        for t in tokens if len(t) >= 2
    )


def _infer_domains(
    message: str, explicit: list[str], *, default_domains: list[str] | None = None, runtime: Any = None
) -> list[str]:
    if explicit:
        return list(dict.fromkeys(explicit))
    has_sys = bool(_SYSTEM_CUE.search(message))
    has_ops = bool(_OPERATIONS_CUE.search(message))
    has_live = bool(_LIVE_CUE.search(message)) or _matches_dynamic_live_plugin(message, runtime)
    has_persona = bool(_PERSONA_CUE.search(message))
    if _HEALTH_QUERY_CUE.search(message) and not re.search(
        r"开启|打开|关闭|停|每小时|每天|预留|冷却|自动.{0,3}(?:发|赞|收藏)|只开|不开|切|换|记",
        message,
    ):
        return ["system"]
    domains: list[str] = []
    if has_ops:
        domains.append("operations")
    if has_live:
        domains.append("live")
    if has_persona:
        domains.append("persona")
    if has_sys:
        domains.append("system")
    return domains or list(default_domains or ["live"])


def _format_health_reply(health: Any) -> str:
    if not isinstance(health, dict):
        return "已读取当前系统健康摘要。"
    model = health.get("model") if isinstance(health.get("model"), dict) else {}
    gateway = health.get("gateway") if isinstance(health.get("gateway"), dict) else {}
    ops = health.get("operations") if isinstance(health.get("operations"), dict) else {}
    quotas = ops.get("quotas") if isinstance(ops.get("quotas"), dict) else (
        health.get("quotas") if isinstance(health.get("quotas"), dict) else {}
    )
    schedules = health.get("schedules") if isinstance(health.get("schedules"), dict) else {}
    parts: list[str] = []
    chat_m = model.get("chat_model") or model.get("active_model") or "未配置"
    bg_m = model.get("background_model") or model.get("responses_model") or "未配置"
    parts.append(f"模型：对话 {chat_m} / 后台 {bg_m}")
    gw_ok = "正常" if gateway.get("connected") else "未连接"
    if gateway.get("latency_ms") is not None:
        gw_ok += f"（{gateway['latency_ms']} ms）"
    parts.append(f"网关：{gw_ok}")
    hr_lim = quotas.get("max_per_hour")
    hr_used = quotas.get("used_per_hour", 0)
    day_lim = quotas.get("max_per_day")
    day_used = quotas.get("used_per_day", 0)
    if hr_lim is not None or day_lim is not None:
        hr_text = "不限" if hr_lim == 0 else str(hr_lim)
        day_text = "不限" if day_lim == 0 else str(day_lim)
        parts.append(f"配额：每小时 {hr_used}/{hr_text}，每日 {day_used}/{day_text}")
    vis = ops.get("visibility_risk") if isinstance(ops.get("visibility_risk"), dict) else {}
    if vis.get("active"):
        parts.append("可见性风险保护中")
    sched_n = schedules.get("total_active_count", 0)
    if sched_n:
        parts.append(f"活跃/待执行排班 {sched_n} 项")
    return "当前系统与配额健康摘要：" + "；".join(parts) + "。"


def _is_pure_health_read(diffs: list[Any]) -> bool:
    return bool(diffs) and all(
        getattr(item, "domain", None) == "system" and getattr(item, "target", None) == "system.health"
        for item in diffs
    )


def _receipt_card_data(
    receipt: ControlExecutionReceipt, *, scope_source: str = "explicit", undone: bool = False
) -> dict[str, Any]:
    diff_items = [item.model_dump(mode="json") for item in (receipt.diffs or receipt.applied_ops)]
    return {
        "batch_id": receipt.batch_id, "request_id": receipt.request_id, "scope": receipt.scope,
        "scope_source": scope_source, "status": "undone" if undone else receipt.status,
        "max_risk_tier": receipt.max_risk_tier, "applied_ops": diff_items, "diffs": diff_items,
        "blocked_t2": [item.model_dump(mode="json") for item in receipt.blocked_t2_ops],
        "active_overrides": receipt.active_overrides, "undoable": bool(receipt.undoable and not undone),
        "undone": undone, "undone_at": receipt.undone_at, "created_at": receipt.created_at,
    }


def _confirmation_card_data(preview: ControlPlanPreview, *, request_id: str) -> dict[str, Any]:
    allowed_scopes = ["session", "persistent"] if preview.dual_scope else [preview.scope]
    master_inactive = any("自主运营总开关处于关闭状态" in w for w in preview.warnings)
    diffs = []
    for item in preview.diffs:
        dumped = item.model_dump(mode="json")
        if (
            master_inactive
            and dumped.get("domain") == "operations"
            and dumped.get("target") in {"pipelines.inbox_enabled", "pipelines.discovery_enabled"}
            and dumped.get("before") is True
        ):
            dumped["before"] = "未运行（总开关关闭）"
        diffs.append(dumped)
    return {
        "request_id": str(request_id), "scope": preview.scope, "scope_source": preview.scope_source,
        "dual_scope": preview.dual_scope, "allowed_scopes": allowed_scopes,
        "max_risk_tier": preview.max_risk_tier, "optimistic_scope_hash": preview.optimistic_scope_hash,
        "diffs": diffs, "blocked_t2": [item.model_dump(mode="json") for item in preview.blocked_t2_ops],
        "warnings": list(preview.warnings), "schedule_ref": preview.schedule_ref,
    }


def _t2_blocked_card_data(preview: ControlPlanPreview) -> dict[str, Any]:
    return {
        "scope": preview.scope,
        "blocked_t2": [item.model_dump(mode="json") for item in preview.blocked_t2_ops],
        "reason": "所涉及的设置属于高风险权限项，需在工作台对应设置页手动操作。",
    }


def schedule_display_fragment(sched: Any) -> str:
    if not isinstance(sched, dict):
        return ""
    label = str(sched.get("label") or "").strip()
    if sched.get("status") in {"paused", "cancelled"}:
        action = "暂停" if sched["status"] == "paused" else "取消"
        return f"已{action}定时自主运营计划（{label}）。"
    if sched.get("status") == "active" and (sched.get("end_local_display") or sched.get("end_local")):
        end_disp = sched.get("end_local_display") or sched.get("end_local")
        return f"已开启自主运营（{label}），预计将于 {end_disp} {operator_facts.schedule_end_action(sched)}。"
    ending = f"，到期后{operator_facts.schedule_end_action(sched)}" if sched.get("stop_on_end") is False else ""
    if sched.get("kind") == "daily_window" and sched.get("start_time") and sched.get("end_time"):
        days = "、".join(sched.get("weekday_labels") or ()) or "每天"
        next_disp = sched.get("next_start_local_display")
        extra = f"（下次于 {next_disp} 开启）" if next_disp else ""
        return f"已设置{days} {sched['start_time']}–{sched['end_time']} 自动运营{extra}{ending}。"
    start_disp = sched.get("start_local_display") or sched.get("start_local")
    end_disp = sched.get("end_local_display") or sched.get("end_local")
    if start_disp and end_disp:
        return f"已预约在 {start_disp} 至 {end_disp} 自动开启自主运营{ending}。"
    return f"已创建定时自主运营计划（{label}）{ending}。" if label else ""


def _receipt_summary_text(receipt: ControlExecutionReceipt, *, already_off: bool = False) -> str:
    if _is_pure_health_read(receipt.diffs):
        text = _format_health_reply(receipt.diffs[0].after)
        if receipt.blocked_t2_ops:
            text += f"另有 {len(receipt.blocked_t2_ops)} 项高风险设置需在设置页手动操作。"
        return text

    sched_msgs = [
        schedule_display_fragment(diff.after)
        for diff in receipt.diffs
        if diff.target in {"schedules.create", "schedules.update", "schedule.create"}
    ]
    sched_msgs = [m for m in sched_msgs if m]
    if sched_msgs:
        text = " ".join(sched_msgs)
    elif len(receipt.diffs) == 1 and receipt.diffs[0].target == "automation.stop":
        text = "自主运营当前已停止。" if already_off else "已请求自主运营收尾。"
    elif receipt.diffs and all(diff.target == "schedules.cancel" for diff in receipt.diffs):
        cancelled_n = sum(1 for diff in receipt.diffs if diff.target == "schedules.cancel")
        text = f"已取消 {cancelled_n} 项定时自主运营计划。"
    else:
        label = _SCOPE_LABELS.get(receipt.scope, receipt.scope)
        count = len(receipt.diffs or receipt.applied_ops)
        text = f"已执行 {count} 项控制调整（{label}）。"
    if receipt.blocked_t2_ops:
        text += f"另有 {len(receipt.blocked_t2_ops)} 项高风险设置需在设置页手动操作。"
    return text


def _confirmation_summary_text(preview: ControlPlanPreview) -> str:
    label = _SCOPE_LABELS.get(preview.scope, preview.scope)
    text = f"已整理好 {len(preview.diffs)} 项调整（{label}），确认后执行。"
    if preview.blocked_t2_ops:
        text += f"已跳过 {len(preview.blocked_t2_ops)} 项高风险设置。"
    return text


def _collect_all_overrides(dispatcher: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for domain, provider in dispatcher.control_registry.providers().items():
        ov = provider.active_overrides(dispatcher.ctx.runtime)
        if isinstance(ov, dict) and ov.get("active"):
            out[domain] = ov
    return out


def _health_read_response(
    dispatcher: Any,
    char: dict[str, Any],
    health_val: Any,
    *,
    receipt: ControlExecutionReceipt | None = None,
    request_id: str = "",
    scope: ControlScope = "session",
    scope_source: str = "explicit",
) -> dict[str, Any]:
    ctx = dispatcher.ctx
    if receipt is None:
        health_spec = dispatcher.control_registry.spec_for("system", "system.health")
        health_diff = ControlDiffItem(
            op_id="read_system_health",
            domain="system",
            target="system.health",
            title=health_spec.title if health_spec else "系统健康与运行摘要",
            kind="field",
            risk_tier="T0",
            allowed_scopes=list(health_spec.allowed_scopes) if health_spec else ["persistent", "session"],
            before=health_val,
            after=health_val,
            reversible=False,
            description=health_spec.description if health_spec else "",
        )
        receipt = ControlExecutionReceipt(
            batch_id=f"read_{uuid4().hex[:12]}",
            request_id=str(request_id or ""),
            scope=scope,
            status="applied",
            max_risk_tier="T0",
            applied_ops=[],
            diffs=[health_diff],
            blocked_t2_ops=[],
            active_overrides=_collect_all_overrides(dispatcher),
            undoable=False,
            undone_at=None,
            created_at=time.time(),
        )
    return {
        "reply_text": _receipt_summary_text(receipt),
        "binding": ctx.control_binding(char),
        "card": {"type": "control_receipt", "data": _receipt_card_data(receipt, scope_source=scope_source)},
        "tool_receipt": {"action": "read", "group": "system.health", "values": health_val},
    }


async def _execute_or_preview_batch(
    dispatcher: Any,
    char: dict[str, Any],
    request_id: str,
    batch: ControlBatch,
    domains: list[str],
    *,
    already_off: bool = False,
) -> dict[str, Any]:
    ctx = dispatcher.ctx
    engine = dispatcher.control_engine
    audit = dispatcher.control_audit

    preview = engine.preview_batch(ctx.runtime, batch)
    if not preview.executable_ops and preview.blocked_t2_ops:
        return {
            "reply_text": "所涉及的设置属于高风险权限项，请前往对应设置页手动调整。",
            "card": {"type": "control_t2_blocked", "data": _t2_blocked_card_data(preview)},
        }

    if preview.max_risk_tier == "T0":
        try:
            receipt = await engine.commit_batch(ctx.runtime, batch, request_id=request_id)
        except ControlConflictError as err:
            return {"reply_text": str(err), "card": None}
        except ValueError as err:
            return {"reply_text": calm_constraint_message(err), "card": None}

        if _is_pure_health_read(receipt.diffs):
            return _health_read_response(
                dispatcher, char, receipt.diffs[0].after, receipt=receipt, scope_source=preview.scope_source
            )

        domains_touched = sorted({d.domain for d in receipt.applied_ops} or set(domains))
        dispatcher.notify_control_updated(
            domains=domains_touched,
            scope=receipt.scope,
            batch_id=receipt.batch_id,
            action="applied",
            active_overrides=receipt.active_overrides,
        )
        return {
            "reply_text": _receipt_summary_text(receipt, already_off=already_off),
            "binding": ctx.control_binding(char),
            "card": {"type": "control_receipt", "data": _receipt_card_data(receipt, scope_source=preview.scope_source)},
            "tool_receipt": {"action": "control", "group": ",".join(domains_touched), "batch_id": receipt.batch_id},
        }

    audit.save_pending_preview(request_id, batch.model_dump(mode="json"))
    return {
        "reply_text": _confirmation_summary_text(preview),
        "binding": ctx.control_binding(char),
        "card": {"type": "control_confirmation", "data": _confirmation_card_data(preview, request_id=request_id)},
    }


def _format_read_value(value: Any) -> str:
    if isinstance(value, bool):
        return "开启" if value else "关闭"
    if value is None:
        return "默认"
    if isinstance(value, dict):
        if "gateway" in value and "model" in value:
            return _format_health_reply(value)
        if not value:
            return "无"
        return "，".join(f"{k}: {_format_read_value(v)}" for k, v in list(value.items())[:6])
    if isinstance(value, (list, tuple)):
        if not value:
            return "无"
        return "、".join(_format_read_value(item) for item in value[:6])
    return str(value)


def _read_control_domains(
    dispatcher: Any,
    char: dict[str, Any],
    domains: list[str],
    scope: ControlScope,
    message: str,
    *,
    request_id: str = "",
) -> dict[str, Any]:
    ctx = dispatcher.ctx
    registry = dispatcher.control_registry
    readable_values: dict[str, Any] = {}
    parts: list[str] = []
    text = message.strip()
    entries: list[tuple[str, str, Any, set[str]]] = []

    for domain in domains:
        if not registry.has_domain(domain):
            continue
        prov = registry.provider(domain)
        raw_snap = prov.read_snapshot(ctx.runtime, scope=scope)
        snap = flatten_dotted_dict(raw_snap) if isinstance(raw_snap, dict) else {}
        for spec in prov.specs():
            if spec.risk_tier == "T2" or spec.kind == "action":
                continue
            if spec.target in snap:
                val = snap[spec.target]
            else:
                try:
                    val = prov.read_value(ctx.runtime, spec.target, scope=scope)
                except Exception:
                    continue
            readable_values[spec.target] = val
            parts.append(f"{spec.title}为{_format_read_value(val)}")
            terms = {spec.title[i : i + 2] for i in range(max(1, len(spec.title) - 1)) if len(spec.title[i : i + 2]) == 2}
            entries.append((spec.target, spec.title, val, terms))

    term_counts: dict[str, int] = {}
    for _, _, _, terms in entries:
        for term in terms:
            term_counts[term] = term_counts.get(term, 0) + 1

    exact_matches: dict[str, Any] = {}
    exact_parts: list[str] = []
    broad_matches: dict[str, Any] = {}
    broad_parts: list[str] = []
    for target, title, val, terms in entries:
        unique_terms = {term for term in terms if term_counts.get(term, 0) == 1}
        if target in text or title in text or any(term in text for term in unique_terms):
            exact_matches[target] = val
            exact_parts.append(f"{title}为{_format_read_value(val)}")
        elif any(term in text for term in terms):
            broad_matches[target] = val
            broad_parts.append(f"{title}为{_format_read_value(val)}")

    selected_values = exact_matches or broad_matches or readable_values
    if "system.health" in readable_values and (
        "system.health" in selected_values or _HEALTH_QUERY_CUE.search(text) or domains == ["system"]
    ):
        return _health_read_response(
            dispatcher,
            char,
            readable_values["system.health"],
            request_id=request_id,
            scope=scope,
            scope_source="explicit",
        )

    selected_parts = exact_parts or broad_parts or parts[:8]
    summary = "，".join(selected_parts) if selected_parts else "已读取当前配置状态"
    return {
        "reply_text": f"当前控制配置：{summary}。",
        "binding": ctx.control_binding(char),
        "card": None,
        "tool_receipt": {"action": "read", "group": ",".join(domains), "values": selected_values},
    }


async def handle_configure_control(
    dispatcher: Any,
    intent: Any,
    char: dict[str, Any],
    request_id: str,
    data: Any,
    task_context: dict[str, Any],
    *,
    clarification: dict[str, Any],
    default_domains: list[str] | None = None,
) -> dict[str, Any]:
    """Run Stage-2 compilation and preview/commit control batch for configure_control intents."""
    ctx = dispatcher.ctx
    registry = dispatcher.control_registry

    domains = _infer_domains(
        data.message, list(getattr(intent, "control_domains", ()) or ()),
        default_domains=default_domains, runtime=ctx.runtime,
    )
    scope_hint = getattr(intent, "control_scope_hint", None) or "auto"
    control_mode = getattr(intent, "control_mode", None) or "auto"
    if control_mode == "read" and domains != ["system"]:
        from ...control import infer_control_scope

        read_scope, _ = infer_control_scope(ctx.runtime, data.message, scope_hint)
        return _read_control_domains(
            dispatcher, char, domains, read_scope, data.message, request_id=request_id
        )

    compile_ctx = dict(task_context or {})
    compile_ctx.setdefault("now_iso", operator_facts.now(ctx.browsing).isoformat())
    if "persona" in domains and "recent_dialogue" not in compile_ctx:
        try:
            recent = ctx.assistant_history(char, ctx.account(), discussion=True)
            if recent:
                compile_ctx["recent_dialogue"] = recent[-6:]
        except Exception:
            pass

    try:
        batch = await compile_control_batch(
            ctx.runtime, registry, domains=domains, scope_hint=scope_hint, message=data.message, context=compile_ctx
        )
        return await _execute_or_preview_batch(dispatcher, char, request_id, batch, domains)
    except ControlClarificationNeeded as err:
        return {"reply_text": str(err), "card": None, **clarification}
    except ValueError as err:
        return {"reply_text": calm_constraint_message(err), "card": None}


async def handle_start_operations(
    dispatcher: Any,
    intent: Any,
    char: dict[str, Any],
    request_id: str,
    data: Any,
    task_context: dict[str, Any],
    *,
    clarification: dict[str, Any],
) -> dict[str, Any]:
    """Route start_operations through ControlPlane T1 confirmation card."""
    ctx = dispatcher.ctx
    registry = dispatcher.control_registry
    scope_hint = getattr(intent, "control_scope_hint", None) or "auto"
    if scope_hint == "auto" and not re.search(r"分钟|小时|定时|排班|预约|\d{1,2}\s*[:：点时]", data.message):
        scope_hint = "session"
    compile_ctx = dict(task_context or {})
    compile_ctx["force_start_operations"] = True
    compile_ctx.setdefault("now_iso", operator_facts.now(ctx.browsing).isoformat())

    try:
        batch = await compile_control_batch(
            ctx.runtime, registry, domains=["operations"], scope_hint=scope_hint, message=data.message, context=compile_ctx
        )
    except ControlClarificationNeeded:
        batch = ControlBatch(
            scope="session",
            scope_source="inferred",
            optimistic_scope_hash=registry.scope_hash(ctx.runtime, ["operations"], scope="session"),
            ops=[ControlOp(domain="operations", target="automation.start", value=True)],
        )
    except ValueError as err:
        return {"reply_text": calm_constraint_message(err), "card": None}

    ops = list(batch.ops)
    has_sched_create = any(op.target in {"schedules.create", "schedule.create"} for op in ops)
    if not has_sched_create and not any(op.target == "automation.start" for op in ops):
        ops.append(ControlOp(domain="operations", target="automation.start", value=True))

    settings_now = ctx.browsing.effective() if hasattr(ctx.browsing, "effective") else ctx.browsing.policy()
    has_pipe_op = any(
        op.target in {"pipelines.discovery_enabled", "pipelines.inbox_enabled"}
        for op in ops
    )
    if not has_pipe_op and not settings_now.get("inbox_enabled") and not settings_now.get("discovery_enabled"):
        ops = [
            ControlOp(domain="operations", target="pipelines.discovery_enabled", value=True),
            ControlOp(domain="operations", target="pipelines.inbox_enabled", value=True),
            *ops,
        ]
    batch = batch.model_copy(update={"ops": ops})
    try:
        return await _execute_or_preview_batch(dispatcher, char, request_id, batch, ["operations"])
    except ValueError as err:
        return {"reply_text": calm_constraint_message(err), "card": None}


async def handle_stop_operations(
    dispatcher: Any,
    char: dict[str, Any],
    request_id: str,
    *,
    already_off: bool = False,
) -> dict[str, Any]:
    """Route stopping operations through T0 ControlBatch receipt + SSE sync."""
    ctx = dispatcher.ctx
    registry = dispatcher.control_registry
    scope_hash = registry.scope_hash(ctx.runtime, ["operations"], scope="session")
    batch = ControlBatch(
        scope="session",
        scope_source="explicit",
        optimistic_scope_hash=scope_hash,
        ops=[ControlOp(domain="operations", target="automation.stop", value=True)],
    )
    return await _execute_or_preview_batch(
        dispatcher, char, request_id, batch, ["operations"], already_off=already_off
    )


async def handle_schedule_operations(
    dispatcher: Any,
    intent: Any,
    char: dict[str, Any],
    request_id: str,
    data: Any,
    task_context: dict[str, Any],
    *,
    clarification: dict[str, Any],
) -> dict[str, Any]:
    """Route schedule_operations (create -> T1 confirmation, cancel -> T0 receipt, list -> read)."""
    ctx = dispatcher.ctx
    registry = dispatcher.control_registry
    spec = getattr(intent, "operation_schedule", None)
    if spec is None:
        return {"reply_text": "你想让我运营多长时间，或在哪段时间自动开启与停止？", "card": None, **clarification}

    if spec.operation == "list":
        items = list_operation_schedules(ctx.browsing, include_finished=False)
        if not items:
            return {
                "reply_text": "当前没有在运行或待执行的定时自主运营计划。",
                "binding": ctx.control_binding(char),
                "card": {"type": "operation_control", "data": browsing_status(ctx.browsing)},
                "tool_receipt": {"action": "read", "group": "operation_schedules", "values": {"count": 0}},
            }
        return {
            "reply_text": "当前的定时自主运营计划：\n" + operator_facts.schedule_listing(items),
            "binding": ctx.control_binding(char),
            "card": {"type": "operation_control", "data": browsing_status(ctx.browsing)},
            "tool_receipt": {"action": "read", "group": "operation_schedules", "values": {"items": items}},
        }

    if spec.operation == "cancel":
        items = list_operation_schedules(ctx.browsing, include_finished=False)
        if spec.schedule_id:
            targets = [item for item in items if item["id"] == spec.schedule_id]
            if not targets:
                return {"reply_text": "找不到对应的定时运营计划。", "card": None}
        elif not items:
            return {
                "reply_text": "当前没有进行中或待执行的定时自主运营计划。",
                "binding": ctx.control_binding(char),
                "card": {"type": "operation_control", "data": browsing_status(ctx.browsing)},
            }
        elif len(items) == 1 or re.search(r"全部|所有|都", data.message):
            targets = items
        else:
            choices = "\n".join(f"{idx}. {item['label']}" for idx, item in enumerate(items, 1))
            return {"reply_text": "有多个定时运营计划，你想取消哪一个？\n" + choices, "card": None, **clarification}
        ops = [
            ControlOp(domain="operations", target="schedules.cancel", value=item["id"], params={"schedule_id": item["id"]})
            for item in targets
        ]
        batch = ControlBatch(
            scope="session",
            scope_source="explicit",
            optimistic_scope_hash=registry.scope_hash(ctx.runtime, ["operations"], scope="session"),
            ops=ops,
        )
        res = await _execute_or_preview_batch(dispatcher, char, request_id, batch, ["operations"])
        if res.get("tool_receipt"):
            res["tool_receipt"] = {
                "action": "update",
                "group": "operation_schedules",
                "values": {"cancelled_ids": [item["id"] for item in targets]},
            }
        return res

    fields = spec.model_dump(mode="json", exclude_unset=True, exclude_none=True)
    if spec.operation == "update":
        if not spec.schedule_id:
            return {"reply_text": "请指定需要修改的排班编号。", "card": None, **clarification}
        try:
            batch = ControlBatch(
                scope="schedule", scope_source="explicit",
                optimistic_scope_hash=registry.scope_hash(ctx.runtime, ["operations"], scope="schedule"),
                ops=[ControlOp(
                    domain="operations", target="schedules.update",
                    value={"schedule_id": spec.schedule_id, **schedule_changes(fields)},
                )],
            )
            return await _execute_or_preview_batch(dispatcher, char, request_id, batch, ["operations"])
        except ValueError as error:
            return {"reply_text": calm_constraint_message(error), "card": None, **clarification}

    # spec.operation == "create"
    now_dt = operator_facts.now(ctx.browsing)
    compile_ctx = dict(task_context or {})
    compile_ctx["now_iso"] = now_dt.isoformat()
    compile_ctx["operation_schedule"] = fields

    try:
        batch = await compile_control_batch(
            ctx.runtime, registry, domains=["operations"], scope_hint="schedule", message=data.message, context=compile_ctx
        )
    except ControlClarificationNeeded as err:
        return {"reply_text": str(err), "card": None, **clarification}
    except ValueError as err:
        return {"reply_text": calm_constraint_message(err), "card": None}

    ops = list(batch.ops)
    if not spec.scope_discovery and not any(op.target == "pipelines.discovery_enabled" for op in ops):
        ops.insert(0, ControlOp(domain="operations", target="pipelines.discovery_enabled", value=False))
    if not spec.scope_inbox and not any(op.target == "pipelines.inbox_enabled" for op in ops):
        ops.insert(0, ControlOp(domain="operations", target="pipelines.inbox_enabled", value=False))
    if not any(op.target == "schedules.create" for op in ops):
        return {
            "reply_text": "请告诉我持续时长（例如 1 小时）或具体的起止时间段。",
            "card": None,
            **clarification,
        }
    try:
        ops = bind_creation(fields, now_dt, batch.schedule_ref, ops)
        schedule_ref = next(op.value for op in ops if op.target == "schedules.create")
        batch = batch.model_copy(update={"ops": ops, "schedule_ref": schedule_ref})
        return await _execute_or_preview_batch(dispatcher, char, request_id, batch, ["operations"])
    except ValueError as err:
        return {"reply_text": calm_constraint_message(err), "card": None}


def _ensure_not_cancelled(card_data: dict[str, Any]) -> None:
    if card_data.get("status") == "cancelled" or card_data.get("cancelled"):
        raise HTTPException(
            409, detail={"code": "CONTROL_PREVIEW_CANCELLED", "message": "该次控制调整已取消，请重新发起请求。"}
        )


async def confirm_control_batch(
    dispatcher: Any,
    request_id: str,
    selected_op_ids: list[str],
    *,
    scope_override: ControlScope | None = None,
) -> dict[str, Any]:
    """Confirm and execute selected operations from a T1 control_confirmation card."""
    ctx, engine, audit = dispatcher.ctx, dispatcher.control_engine, dispatcher.control_audit

    async with ctx.lock:
        row = ctx.current_turn(request_id)
        char = ctx.runtime.character
        result = json.loads(row["result"])
        card = result.get("card") or {}
        card_data = card.get("data") if isinstance(card.get("data"), dict) else {}
        _ensure_not_cancelled(card_data)
        if card.get("type") == "control_receipt":
            return ctx.visible_turn(row)
        if card.get("type") != "control_confirmation":
            raise HTTPException(404, "这段对话没有对应的控制确认卡片")
        if result.get("binding", {}).get("scope", [])[:3] != ctx.control_binding(char).get("scope", [])[:3]:
            raise HTTPException(409, detail={"code": "CONTROL_SCOPE_CONFLICT", "message": "账号或角色已切换，请重新操作。"})

        pending_raw = audit.get_pending_preview(request_id)
        if pending_raw is None:
            raise HTTPException(409, detail={"code": "CONTROL_PREVIEW_MISSING", "message": "确认预览已失效，请重新发起控制请求。"})
        batch = ControlBatch.model_validate(pending_raw)

        # Verify optimistic scope lock against the original preview snapshot before applying scope override.
        try:
            current_preview = engine.preview_batch(ctx.runtime, batch)
        except ValueError as err:
            raise HTTPException(400, str(err)) from None
        if batch.optimistic_scope_hash and batch.optimistic_scope_hash != current_preview.optimistic_scope_hash:
            raise HTTPException(409, detail={"code": "CONTROL_SCOPE_CONFLICT", "message": "当前状态已发生变化，请先刷新状态后再确认。"})

        effective_batch = batch
        if scope_override is not None and scope_override != batch.scope:
            if not card.get("data", {}).get("dual_scope"):
                raise HTTPException(400, "当前批次不支持切换作用域")
            effective_batch = batch.model_copy(
                update={"scope": scope_override, "scope_source": "explicit", "optimistic_scope_hash": ""}
            )

        try:
            receipt = await engine.commit_batch(
                ctx.runtime, effective_batch, request_id=request_id, selected_op_ids=selected_op_ids
            )
        except ControlConflictError as err:
            raise HTTPException(409, detail={"code": err.code, "message": str(err)}) from None
        except ValueError as err:
            raise HTTPException(400, calm_constraint_message(err)) from None

        audit.delete_pending_preview(request_id)
        result["card"] = {"type": "control_receipt", "data": _receipt_card_data(receipt, scope_source=effective_batch.scope_source)}
        result["reply_text"] = _receipt_summary_text(receipt)
        result["binding"] = ctx.control_binding(char)
        result["account_id"] = ctx.account()
        if "execution_scope" in result:
            result["execution_scope"] = ctx.runtime.tasks.scope()
        ctx.store.execute("UPDATE operator_chat_turns SET result=? WHERE request_id=?", (dump(result), request_id))

        domains_touched = sorted({d.domain for d in receipt.applied_ops} or {"live"})
        dispatcher.notify_control_updated(
            domains=domains_touched, scope=receipt.scope, batch_id=receipt.batch_id,
            action="applied", active_overrides=receipt.active_overrides,
        )
        return ctx.visible_turn(ctx.current_turn(request_id))


async def refresh_control_confirmation(dispatcher: Any, request_id: str) -> dict[str, Any]:
    """Recompute live diffs and optimistic_scope_hash on a pending control_confirmation card."""
    ctx, engine, audit = dispatcher.ctx, dispatcher.control_engine, dispatcher.control_audit

    async with ctx.lock:
        row = ctx.current_turn(request_id)
        result = json.loads(row["result"])
        card = result.get("card") or {}
        card_data = card.get("data") if isinstance(card.get("data"), dict) else {}
        _ensure_not_cancelled(card_data)
        if card.get("type") != "control_confirmation":
            raise HTTPException(404, "这段对话没有对应的控制确认卡片")
        if result.get("account_id", ctx.account()) != ctx.account():
            raise HTTPException(409, "请切换到原账号查看这项操作。")

        pending_raw = audit.get_pending_preview(request_id)
        if pending_raw is None:
            raise HTTPException(409, "确认预览已失效，请重新发起控制请求。")
        batch = ControlBatch.model_validate(pending_raw)
        preview = engine.preview_batch(ctx.runtime, batch)
        audit.save_pending_preview(
            request_id, batch.model_copy(update={"optimistic_scope_hash": preview.optimistic_scope_hash}).model_dump(mode="json")
        )

        result["binding"] = ctx.control_binding(ctx.runtime.character)
        result["account_id"] = ctx.account()
        result["card"] = {"type": "control_confirmation", "data": _confirmation_card_data(preview, request_id=request_id)}
        ctx.store.execute("UPDATE operator_chat_turns SET result=? WHERE request_id=?", (dump(result), request_id))
        return ctx.visible_turn(ctx.current_turn(request_id))


async def cancel_control_batch(dispatcher: Any, request_id: str) -> dict[str, Any]:
    """Cancel a pending T1 control_confirmation batch without executing or creating overrides/schedules."""
    ctx = dispatcher.ctx
    audit = dispatcher.control_audit

    async with ctx.lock:
        row = ctx.current_turn(request_id)
        char = ctx.runtime.character
        result = json.loads(row["result"])
        card = result.get("card") or {}
        card_data = dict(card.get("data")) if isinstance(card.get("data"), dict) else {}
        if card.get("type") == "control_receipt" and card_data.get("status") != "cancelled":
            raise HTTPException(409, "该次控制调整已执行，无法取消。")
        if card.get("type") not in {"control_confirmation", "control_receipt"}:
            raise HTTPException(404, "这段对话没有对应的控制确认卡片")
        if card_data.get("status") == "cancelled" or card_data.get("cancelled"):
            audit.delete_pending_preview(request_id)
            return ctx.visible_turn(row)
        binding = result.get("binding")
        if isinstance(binding, dict) and binding.get("scope", [])[:3] != ctx.control_binding(char).get("scope", [])[:3]:
            raise HTTPException(409, detail={"code": "CONTROL_SCOPE_CONFLICT", "message": "账号或角色已切换，请重新操作。"})

        audit.delete_pending_preview(request_id)
        card_data["status"] = "cancelled"
        card_data["cancelled"] = True
        card_data["message"] = "已取消本次控制调整。"
        result["card"] = {"type": card.get("type"), "data": card_data}
        result["reply_text"] = "已取消本次控制调整。"
        result["binding"] = ctx.control_binding(char)
        result["account_id"] = ctx.account()
        ctx.store.execute("UPDATE operator_chat_turns SET result=? WHERE request_id=?", (dump(result), request_id))
        return ctx.visible_turn(ctx.current_turn(request_id))


async def undo_control_batch(dispatcher: Any, batch_id: str) -> dict[str, Any]:
    """Undo a previously applied control batch after verifying no drift has occurred."""
    ctx = dispatcher.ctx
    engine = dispatcher.control_engine
    audit = dispatcher.control_audit

    async with ctx.lock:
        record = audit.get_batch(batch_id)
        if record is None:
            raise HTTPException(404, "找不到对应的控制执行记录")
        char = ctx.runtime.character
        if record["character_id"] != char["id"] or record["account_id"] != ctx.account():
            raise HTTPException(
                409,
                detail={"code": "CONTROL_SCOPE_CONFLICT", "message": "请切换回原账号和角色后再撤销。"},
            )

        undo_result = await engine.undo_batch(ctx.runtime, batch_id)
        if undo_result.status == "conflict":
            raise HTTPException(
                409,
                detail={
                    "code": "CONTROL_UNDO_CONFLICT",
                    "message": undo_result.error or "配置已被其他操作修改，无法安全撤销。",
                    "details": {"conflicts": undo_result.conflicts},
                },
            )
        if undo_result.status in {"not_reversible", "already_undone"}:
            raise HTTPException(
                409,
                detail={
                    "code": "CONTROL_UNDO_INVALID",
                    "message": undo_result.error or "该控制记录不支持撤销。",
                },
            )

        req_id = record["request_id"]
        if req_id and (turn_row := ctx.turn(req_id)):
            turn_res = json.loads(turn_row["result"])
            card = turn_res.get("card") or {}
            if card.get("type") == "control_receipt" and (card.get("data") or {}).get("batch_id") == batch_id:
                card["data"]["status"] = "undone"
                card["data"]["undone"] = True
                card["data"]["undoable"] = False
                card["data"]["undone_at"] = undo_result.undone_at
                turn_res["card"] = card
                ctx.store.execute(
                    "UPDATE operator_chat_turns SET result=? WHERE request_id=?",
                    (dump(turn_res), req_id),
                )

        domains_touched = sorted({op.domain for op in undo_result.restored_ops} or {"live"})
        dispatcher.notify_control_updated(
            domains=domains_touched,
            scope=record["scope"],
            batch_id=batch_id,
            action="undone",
            active_overrides=_collect_all_overrides(dispatcher),
        )
        return undo_result.model_dump(mode="json")


def control_catalog(dispatcher: Any) -> dict[str, Any]:
    """Return all registered ControlFieldSpecs flat and grouped by domain."""
    specs = dispatcher.control_registry.catalog()
    by_domain: dict[str, list[dict[str, Any]]] = {}
    serialized: list[dict[str, Any]] = []
    for spec in specs:
        item = spec.model_dump(mode="json")
        serialized.append(item)
        by_domain.setdefault(spec.domain, []).append(item)
    return {"specs": serialized, "domains": by_domain}


def control_overrides(dispatcher: Any, domain: str | None = None) -> dict[str, Any]:
    """Return active session/schedule overrides across all or a specific domain."""
    registry = dispatcher.control_registry
    if domain is not None:
        if not registry.has_domain(domain):
            raise HTTPException(404, f"未知控制域：{domain}")
        ov = registry.provider(domain).active_overrides(dispatcher.ctx.runtime)
        return {"overrides": {domain: ov}}
    return {"overrides": _collect_all_overrides(dispatcher)}


async def clear_control_overrides(dispatcher: Any, domain: str) -> dict[str, Any]:
    """Clear active overrides for a domain and notify SSE subscribers."""
    registry = dispatcher.control_registry
    if not registry.has_domain(domain):
        raise HTTPException(404, f"未知控制域：{domain}")
    prov = registry.provider(domain)
    res = prov.clear_overrides(dispatcher.ctx.runtime)
    if inspect.isawaitable(res):
        res = await res
    cleared_domains = [domain]
    if domain == "live" and registry.has_domain("persona"):
        persona_prov = registry.provider("persona")
        persona_ov = persona_prov.active_overrides(dispatcher.ctx.runtime)
        if isinstance(persona_ov, dict) and persona_ov.get("active"):
            p_res = persona_prov.clear_overrides(dispatcher.ctx.runtime)
            if inspect.isawaitable(p_res):
                await p_res
            cleared_domains.append("persona")
    dispatcher.notify_control_updated(
        domains=cleared_domains,
        scope="persistent",
        batch_id=None,
        action="cleared",
        active_overrides=_collect_all_overrides(dispatcher),
    )
    return {"domain": domain, "cleared": True, "active_overrides": res}
