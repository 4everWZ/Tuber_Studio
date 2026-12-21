"""Read-only control card projections used by the transcript and dispatcher."""

from typing import Any

from ...core.control_plane import ControlExecutionReceipt, ControlPlanPreview
from .lookup import operator_facts

_SCOPE_LABELS = {"session": "仅本次有效", "persistent": "永久设置", "schedule": "排班预设"}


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
        "preview_version": preview.preview_version, "expires_at": preview.expires_at,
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


def project_control_turn(controls, request_id, result):
    """Project independent control outcomes into the transcript without mutating domain state."""
    card = result.get("card") or {}
    data = card.get("data") or {}
    if card.get("type") == "control_confirmation":
        record = controls.audit.preview_record(request_id)
        if record and record["status"] == "expired":
            return result | {
                "card": {"type": "control_confirmation", "data": data | {
                    "status": "expired", "cancelled": True, "message": "该次控制确认已过期，请重新发起。",
                }},
                "reply_text": "该次控制确认已过期，请重新发起。",
            }
        if record and record["status"] == "cancelled":
            return result | {
                "card": {"type": "control_confirmation", "data": data | {
                    "status": "cancelled", "cancelled": True, "message": "已取消本次控制调整。",
                }},
                "reply_text": "已取消本次控制调整。",
            }
        if record and record["status"] == "applied":
            receipt = ControlExecutionReceipt.model_validate(record["resolution"]["receipt"])
            result = result | {
                "card": {"type": "control_receipt", "data": _receipt_card_data(
                    receipt, scope_source=record["resolution"]["scope_source"],
                )},
                "reply_text": _receipt_summary_text(receipt),
            }
            card = result["card"]
            data = card["data"]
    if card.get("type") == "control_receipt" and data.get("batch_id"):
        audit = controls.audit.get_batch(data["batch_id"])
        if audit and audit["status"] == "undone":
            result = result | {"card": card | {"data": data | {
                "status": "undone", "undone": True, "undoable": False, "undone_at": audit["undone_at"],
            }}}
    return result
