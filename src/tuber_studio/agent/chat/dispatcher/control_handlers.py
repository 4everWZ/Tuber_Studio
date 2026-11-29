"""Control Plane dispatch, confirmation, refresh, undo, and catalog/override helpers."""

from __future__ import annotations

import inspect
import json
import re
from typing import Any

from fastapi import HTTPException

from ....core.control_plane import (
    ControlBatch,
    ControlExecutionReceipt,
    ControlPlanPreview,
    ControlScope,
)
from ....core.store import dump
from ...control import (
    ControlClarificationNeeded,
    ControlConflictError,
    compile_control_batch,
)

_SYSTEM_CUE = re.compile(
    r"系统健康|健康摘要|系统状态|凭据|密钥|api[_ -]?key|网关|登录|号主绑定|清库|清理.{0,4}库|记忆总开关|历史引用.{0,4}开关",
    re.I,
)
_LIVE_CUE = re.compile(
    r"直播|开播|preset|chat|歌回|点歌|海龟汤|你画我猜|吐槽|Q\s*版|成熟版|形象|立绘|画布|节目单|排班|预约|恢复默认|覆盖",
    re.I,
)
_SCOPE_LABELS = {
    "session": "仅本次有效",
    "persistent": "永久设置",
    "schedule": "排班预设",
}


def _infer_domains(message: str, explicit: list[str]) -> list[str]:
    if explicit:
        return list(dict.fromkeys(explicit))
    has_sys = bool(_SYSTEM_CUE.search(message))
    has_live = bool(_LIVE_CUE.search(message))
    if has_sys and has_live:
        return ["live", "system"]
    if has_sys:
        return ["system"]
    return ["live"]


def _receipt_card_data(
    receipt: ControlExecutionReceipt,
    *,
    scope_source: str = "explicit",
    undone: bool = False,
) -> dict[str, Any]:
    diff_items = [item.model_dump(mode="json") for item in (receipt.diffs or receipt.applied_ops)]
    return {
        "batch_id": receipt.batch_id,
        "request_id": receipt.request_id,
        "scope": receipt.scope,
        "scope_source": scope_source,
        "status": "undone" if undone else receipt.status,
        "max_risk_tier": receipt.max_risk_tier,
        "applied_ops": diff_items,
        "diffs": diff_items,
        "blocked_t2": [item.model_dump(mode="json") for item in receipt.blocked_t2_ops],
        "active_overrides": receipt.active_overrides,
        "undoable": bool(receipt.undoable and not undone),
        "undone": undone,
        "undone_at": receipt.undone_at,
        "created_at": receipt.created_at,
    }


def _confirmation_card_data(preview: ControlPlanPreview, *, request_id: str) -> dict[str, Any]:
    allowed_scopes = ["session", "persistent"] if preview.dual_scope else [preview.scope]
    return {
        "request_id": str(request_id),
        "scope": preview.scope,
        "scope_source": preview.scope_source,
        "dual_scope": preview.dual_scope,
        "allowed_scopes": allowed_scopes,
        "max_risk_tier": preview.max_risk_tier,
        "optimistic_scope_hash": preview.optimistic_scope_hash,
        "diffs": [item.model_dump(mode="json") for item in preview.diffs],
        "blocked_t2": [item.model_dump(mode="json") for item in preview.blocked_t2_ops],
        "warnings": list(preview.warnings),
        "schedule_ref": preview.schedule_ref,
    }


def _t2_blocked_card_data(preview: ControlPlanPreview) -> dict[str, Any]:
    return {
        "scope": preview.scope,
        "blocked_t2": [item.model_dump(mode="json") for item in preview.blocked_t2_ops],
        "reason": "所涉及的设置属于高风险权限项，需在工作台对应设置页手动操作。",
    }


def _receipt_summary_text(receipt: ControlExecutionReceipt) -> str:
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


async def handle_configure_control(
    dispatcher: Any,
    intent: Any,
    char: dict[str, Any],
    request_id: str,
    data: Any,
    task_context: dict[str, Any],
    *,
    clarification: dict[str, Any],
) -> dict[str, Any]:
    """Run Stage-2 compilation and preview/commit control batch for configure_control intents."""
    ctx = dispatcher.ctx
    registry = dispatcher.control_registry
    engine = dispatcher.control_engine
    audit = dispatcher.control_audit

    domains = _infer_domains(data.message, list(getattr(intent, "control_domains", ()) or ()))
    scope_hint = getattr(intent, "control_scope_hint", None) or "auto"

    try:
        batch = await compile_control_batch(
            ctx.runtime,
            registry,
            domains=domains,
            scope_hint=scope_hint,
            message=data.message,
            context=task_context,
        )
        preview = engine.preview_batch(ctx.runtime, batch)
    except ControlClarificationNeeded as err:
        return {"reply_text": str(err), "card": None, **clarification}
    except ValueError as err:
        return {"reply_text": str(err), "card": None}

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
        domains_touched = sorted({d.domain for d in receipt.applied_ops} or set(domains))
        dispatcher.notify_control_updated(
            domains=domains_touched,
            scope=receipt.scope,
            batch_id=receipt.batch_id,
            action="applied",
            active_overrides=receipt.active_overrides,
        )
        return {
            "reply_text": _receipt_summary_text(receipt),
            "binding": ctx.control_binding(char),
            "card": {
                "type": "control_receipt",
                "data": _receipt_card_data(receipt, scope_source=preview.scope_source),
            },
            "tool_receipt": {
                "action": "control",
                "group": ",".join(domains_touched),
                "batch_id": receipt.batch_id,
            },
        }

    audit.save_pending_preview(request_id, batch.model_dump(mode="json"))
    return {
        "reply_text": _confirmation_summary_text(preview),
        "binding": ctx.control_binding(char),
        "card": {
            "type": "control_confirmation",
            "data": _confirmation_card_data(preview, request_id=request_id),
        },
    }


async def confirm_control_batch(
    dispatcher: Any,
    request_id: str,
    selected_op_ids: list[str],
    *,
    scope_override: ControlScope | None = None,
) -> dict[str, Any]:
    """Confirm and execute selected operations from a T1 control_confirmation card."""
    ctx = dispatcher.ctx
    engine = dispatcher.control_engine
    audit = dispatcher.control_audit

    async with ctx.lock:
        row = ctx.current_turn(request_id)
        char = ctx.runtime.character
        result = json.loads(row["result"])
        card = result.get("card") or {}
        if card.get("type") == "control_receipt":
            return ctx.visible_turn(row)
        if card.get("type") != "control_confirmation":
            raise HTTPException(404, "这段对话没有对应的控制确认卡片")
        if result.get("binding", {}).get("scope", [])[:3] != ctx.control_binding(char).get("scope", [])[:3]:
            raise HTTPException(
                409,
                detail={"code": "CONTROL_SCOPE_CONFLICT", "message": "账号或角色已切换，请重新操作。"},
            )

        pending_raw = audit.get_pending_preview(request_id)
        if pending_raw is None:
            raise HTTPException(
                409,
                detail={"code": "CONTROL_PREVIEW_MISSING", "message": "确认预览已失效，请重新发起控制请求。"},
            )
        batch = ControlBatch.model_validate(pending_raw)

        # Verify optimistic scope lock against the original preview snapshot before applying scope override.
        try:
            current_preview = engine.preview_batch(ctx.runtime, batch)
        except ValueError as err:
            raise HTTPException(400, str(err)) from None
        if batch.optimistic_scope_hash and batch.optimistic_scope_hash != current_preview.optimistic_scope_hash:
            raise HTTPException(
                409,
                detail={"code": "CONTROL_SCOPE_CONFLICT", "message": "当前状态已发生变化，请先刷新状态后再确认。"},
            )

        effective_batch = batch
        if scope_override is not None and scope_override != batch.scope:
            if not card.get("data", {}).get("dual_scope"):
                raise HTTPException(400, "当前批次不支持切换作用域")
            effective_batch = batch.model_copy(
                update={
                    "scope": scope_override,
                    "scope_source": "explicit",
                    "optimistic_scope_hash": "",
                }
            )

        try:
            receipt = await engine.commit_batch(
                ctx.runtime,
                effective_batch,
                request_id=request_id,
                selected_op_ids=selected_op_ids,
            )
        except ControlConflictError as err:
            raise HTTPException(409, detail={"code": err.code, "message": str(err)}) from None
        except ValueError as err:
            raise HTTPException(400, str(err)) from None

        audit.delete_pending_preview(request_id)
        result["card"] = {
            "type": "control_receipt",
            "data": _receipt_card_data(receipt, scope_source=effective_batch.scope_source),
        }
        result["reply_text"] = _receipt_summary_text(receipt)
        result["binding"] = ctx.control_binding(char)
        ctx.store.execute(
            "UPDATE operator_chat_turns SET result=? WHERE request_id=?",
            (dump(result), request_id),
        )

        domains_touched = sorted({d.domain for d in receipt.applied_ops} or {"live"})
        dispatcher.notify_control_updated(
            domains=domains_touched,
            scope=receipt.scope,
            batch_id=receipt.batch_id,
            action="applied",
            active_overrides=receipt.active_overrides,
        )
        return ctx.visible_turn(ctx.current_turn(request_id))


async def refresh_control_confirmation(dispatcher: Any, request_id: str) -> dict[str, Any]:
    """Recompute live diffs and optimistic_scope_hash on a pending control_confirmation card."""
    ctx = dispatcher.ctx
    engine = dispatcher.control_engine
    audit = dispatcher.control_audit

    async with ctx.lock:
        row = ctx.current_turn(request_id)
        result = json.loads(row["result"])
        card = result.get("card") or {}
        if card.get("type") != "control_confirmation":
            raise HTTPException(404, "这段对话没有对应的控制确认卡片")
        if result.get("account_id", ctx.account()) != ctx.account():
            raise HTTPException(409, "请切换到原账号查看这项操作。")

        pending_raw = audit.get_pending_preview(request_id)
        if pending_raw is None:
            raise HTTPException(409, "确认预览已失效，请重新发起控制请求。")
        batch = ControlBatch.model_validate(pending_raw)
        preview = engine.preview_batch(ctx.runtime, batch)
        updated_batch = batch.model_copy(update={"optimistic_scope_hash": preview.optimistic_scope_hash})
        audit.save_pending_preview(request_id, updated_batch.model_dump(mode="json"))

        result["binding"] = ctx.control_binding(ctx.runtime.character)
        result["account_id"] = ctx.account()
        result["card"] = {
            "type": "control_confirmation",
            "data": _confirmation_card_data(preview, request_id=request_id),
        }
        ctx.store.execute(
            "UPDATE operator_chat_turns SET result=? WHERE request_id=?",
            (dump(result), request_id),
        )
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
    dispatcher.notify_control_updated(
        domains=[domain],
        scope="persistent",
        batch_id=None,
        action="cleared",
        active_overrides=_collect_all_overrides(dispatcher),
    )
    return {"domain": domain, "cleared": True, "active_overrides": res}
