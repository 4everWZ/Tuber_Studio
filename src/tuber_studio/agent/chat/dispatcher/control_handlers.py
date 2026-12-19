"""Control Plane dispatch, confirmation, refresh, undo, and catalog/override helpers."""

from __future__ import annotations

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
    ControlScope,
    flatten_dotted_dict,
)
from ....core.store import dump
from ....live.facade import live_facade
from ....operations.facade import browsing_status, list_operation_schedules
from ...control import ControlClarificationNeeded, ControlConflictError, compile_control_batch
from ...control.schedule_payload import bind_creation, schedule_changes
from ..control_cards import (
    _confirmation_card_data,
    _confirmation_summary_text,
    _format_health_reply,
    _is_pure_health_read,
    _receipt_card_data,
    _receipt_summary_text,
    _t2_blocked_card_data,
    project_control_turn,
)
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


def _collect_all_overrides(dispatcher: Any) -> dict[str, Any]:
    return dispatcher.controls.active_overrides()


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
    controls = dispatcher.controls

    preview = controls.preview(batch)
    if not preview.executable_ops and preview.blocked_t2_ops:
        return {
            "reply_text": "所涉及的设置属于高风险权限项，请前往对应设置页手动调整。",
            "card": {"type": "control_t2_blocked", "data": _t2_blocked_card_data(preview)},
        }

    if preview.max_risk_tier == "T0":
        try:
            receipt = await controls.apply_t0(batch, request_id=request_id)
        except ControlConflictError as err:
            return {"reply_text": str(err), "card": None}
        except ValueError as err:
            return {"reply_text": calm_constraint_message(err), "card": None}

        if _is_pure_health_read(receipt.diffs):
            return _health_read_response(
                dispatcher, char, receipt.diffs[0].after, receipt=receipt, scope_source=preview.scope_source
            )

        domains_touched = sorted({d.domain for d in receipt.applied_ops} or set(domains))
        return {
            "reply_text": _receipt_summary_text(receipt, already_off=already_off),
            "binding": ctx.control_binding(char),
            "card": {"type": "control_receipt", "data": _receipt_card_data(receipt, scope_source=preview.scope_source)},
            "tool_receipt": {"action": "control", "group": ",".join(domains_touched), "batch_id": receipt.batch_id},
        }

    try:
        preview = await controls.stage(request_id, batch)
    except (ControlConflictError, ValueError) as err:
        return {"reply_text": calm_constraint_message(err), "card": None}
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


def _control_error(error):
    if isinstance(error, ControlConflictError):
        return HTTPException(409, detail={"code": error.code, "message": str(error), "details": {"conflicts": error.conflicts}})
    if isinstance(error, LookupError):
        return HTTPException(404, str(error))
    return HTTPException(400, calm_constraint_message(error))


def _save_result(ctx, request_id, result):
    result["binding"] = ctx.control_binding(ctx.runtime.character)
    result["account_id"] = ctx.account()
    if "execution_scope" in result:
        result["execution_scope"] = ctx.runtime.tasks.scope()
    ctx.store.execute("UPDATE operator_chat_turns SET result=? WHERE request_id=?", (dump(result), request_id))
    return ctx.visible_turn(ctx.current_turn(request_id))


async def confirm_control_batch(
    dispatcher: Any, request_id: str, selected_op_ids: list[str], *,
    scope_override: ControlScope | None = None,
) -> dict[str, Any]:
    ctx = dispatcher.ctx
    async with ctx.lock:
        row = ctx.current_turn(request_id)
        result = project_control_turn(dispatcher.controls, request_id, json.loads(row["result"]))
        card = result.get("card") or {}
        _ensure_not_cancelled(card.get("data") or {})
        if card.get("type") == "control_receipt":
            return ctx.visible_turn(row)
        if card.get("type") != "control_confirmation":
            raise HTTPException(404, "这段对话没有对应的控制确认卡片")
        try:
            receipt = await dispatcher.controls.confirm(request_id, selected_op_ids, scope_override=scope_override)
        except (ControlConflictError, ValueError, LookupError) as error:
            raise _control_error(error) from None
        record = dispatcher.controls.audit.preview_record(request_id)
        scope_source = record["resolution"]["scope_source"]
        result["card"] = {"type": "control_receipt", "data": _receipt_card_data(receipt, scope_source=scope_source)}
        result["reply_text"] = _receipt_summary_text(receipt)
        return _save_result(ctx, request_id, result)


async def refresh_control_confirmation(dispatcher: Any, request_id: str) -> dict[str, Any]:
    ctx = dispatcher.ctx
    async with ctx.lock:
        row = ctx.current_turn(request_id)
        result = project_control_turn(dispatcher.controls, request_id, json.loads(row["result"]))
        card = result.get("card") or {}
        _ensure_not_cancelled(card.get("data") or {})
        if card.get("type") != "control_confirmation":
            raise HTTPException(404, "这段对话没有对应的控制确认卡片")
        try:
            preview = await dispatcher.controls.refresh(request_id)
        except (ControlConflictError, ValueError, LookupError) as error:
            raise _control_error(error) from None
        result["card"] = {"type": "control_confirmation", "data": _confirmation_card_data(preview, request_id=request_id)}
        return _save_result(ctx, request_id, result)


async def cancel_control_batch(dispatcher: Any, request_id: str) -> dict[str, Any]:
    ctx = dispatcher.ctx
    async with ctx.lock:
        row = ctx.current_turn(request_id)
        result = project_control_turn(dispatcher.controls, request_id, json.loads(row["result"]))
        card = result.get("card") or {}
        if card.get("type") == "control_receipt":
            raise HTTPException(409, "该次控制调整已执行，无法取消。")
        if card.get("type") != "control_confirmation":
            raise HTTPException(404, "这段对话没有对应的控制确认卡片")
        if (card.get("data") or {}).get("cancelled"):
            return ctx.visible_turn(row)
        try:
            await dispatcher.controls.cancel(request_id)
        except (ControlConflictError, ValueError, LookupError) as error:
            raise _control_error(error) from None
        result = project_control_turn(dispatcher.controls, request_id, result)
        return _save_result(ctx, request_id, result)


async def undo_control_batch(dispatcher: Any, batch_id: str) -> dict[str, Any]:
    try:
        result = await dispatcher.controls.undo(batch_id)
    except (ControlConflictError, ValueError, LookupError) as error:
        raise _control_error(error) from None
    return result.model_dump(mode="json")


def control_catalog(dispatcher: Any) -> dict[str, Any]:
    return dispatcher.controls.catalog()


def control_overrides(dispatcher: Any, domain: str | None = None) -> dict[str, Any]:
    return dispatcher.controls.overrides(domain)


async def clear_control_overrides(dispatcher: Any, domain: str) -> dict[str, Any]:
    return await dispatcher.controls.clear_overrides(domain)
