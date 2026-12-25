"""L4 agent routes (`/api/v1/agent/*`): chat, private-call voice/guards, owner memory, reply selections, tasks."""

from __future__ import annotations

import json
import time
from typing import Literal
from uuid import UUID

from fastapi import Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import Field

from ...agent.api.owner_memory import (
    Confirmation,
    Proposal,
    SourceLookup,
    build_memory_proposal,
)
from ...agent.chat import OperatorChat
from ...agent.chat.dispatcher.control_handlers import cancel_control_batch as _cancel_control_batch
from ...agent.chat.lookup.reply_operations import ReplySelection
from ...agent.chat.media import OwnerImageUpload
from ...agent.chat.models import ChatTurn, ControlConfirmation
from ...agent.chat.voice_handoff import VoiceHandoff
from ...agent.fault_mail import FaultLetter
from ...agent.goals import (
    AlwaysOnGoalRunner,
    GoalCreate,
    GoalDepthError,
    GoalDomain,
    GoalScope,
    GoalStatus,
    GoalTrigger,
)
from ...agent.goals.execution import GoalTaskControls
from ...agent.memory_organizer import MemorySuggestion
from ...agent.memory_organizer.owner_memory import (
    MemoryUse,
    Search,
    check_use,
    citation,
    private_rows,
)
from ...agent.voice import origin as voice_origin
from ...core.models import StrictModel
from ...core.store import dump
from ...persona.memory.daily import MemoryChanged
from ...persona.memory.sources import memory_transaction
from .agent_tasks import register_task_routes
from .agent_voice import register_voice_routes
from .control import ControlConfirmRequest
from .system import ERROR_RESPONSES

__all__ = ["register_agent_routes", "register_task_routes"]


class GoalControlReason(StrictModel):
    reason: str = Field(default="", max_length=500)


class GoalResumeBody(StrictModel):
    next_run_at: float | None = Field(default=None, ge=0.0)


class GoalApproveBody(StrictModel):
    step_id: str | None = Field(default=None, max_length=120)
    approved: bool = True
    approved_by: str = Field(default="owner", max_length=80)
    decision_note: str = Field(default="", max_length=300)
    resume: bool = True


class GoalStepBody(StrictModel):
    limit: int | None = Field(default=None, ge=1, le=20)
    account_id: str | None = Field(default=None, max_length=100)
    character_id: str | None = Field(default=None, max_length=100)


def register_agent_routes(
    app,
    runtime,
    store,
    browsing,
    dynamics,
    comments,
    messages,
    auth,
    *,
    call_guards: dict | None = None,
):
    """Register all `/api/v1/agent/*` routes and return the initialized OperatorChat instance."""
    require_admin = auth.require_admin
    deps = [Depends(require_admin)]
    prefix = "/api/v1/agent"
    guards = call_guards if call_guards is not None else {}
    app.state.call_guards = guards

    operator_chat = OperatorChat(runtime, store, browsing, dynamics)
    register_task_routes(app, runtime.tasks, require_admin, owner_media=operator_chat.context.media, admin_guard=auth.admin_guard)

    @app.get(prefix + "/fault-letters", dependencies=deps, response_model=list[FaultLetter], tags=["agent"])
    async def fault_letters(before: int | None = Query(None, ge=1, le=2**63 - 1), limit: int = Query(20, ge=1, le=50)):
        return runtime.fault_mail.recent(before=before, limit=limit)

    @app.get(prefix + "/fault-letters/{identity}", dependencies=deps, response_model=FaultLetter,
             responses=ERROR_RESPONSES, tags=["agent"])
    async def fault_letter(identity: int):
        letter = runtime.fault_mail.view(identity)
        if letter is None:
            raise HTTPException(404, "未找到当前角色的故障信")
        return letter

    # --- Operator Chat (14) ---
    @app.get(prefix + "/chat", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def chat_history(limit: int = Query(20, ge=1, le=100), before: UUID | None = None):
        return operator_chat.history(limit, str(before) if before else None)

    @app.get(prefix + "/chat/sessions", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def chat_sessions(limit: int = Query(20, ge=1, le=100)):
        return operator_chat.sessions(limit)

    @app.get(prefix + "/chat/source/{request_id}", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def chat_source(request_id: UUID, offset: int = Query(0, ge=0), revision: str | None = None):
        return operator_chat.context.original(request_id, offset=offset, revision=revision)

    @app.post(prefix + "/chat/attachments", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def upload_chat_image(data: OwnerImageUpload, request: Request):
        return await operator_chat.context.media.upload(data, auth.admin_guard(request))

    @app.post(prefix + "/chat", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def chat_send(data: ChatTurn, request: Request):
        data._owner_authorized = auth.admin_guard(request)
        return await operator_chat.send(data)

    @app.delete(prefix + "/chat", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def chat_clear():
        return await operator_chat.clear()

    @app.get(prefix + "/chat/events", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def chat_delivery_events():
        return StreamingResponse(
            operator_chat.transport.delivery_events(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    @app.post(prefix + "/chat/stream", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def chat_stream(data: ChatTurn, request: Request):
        data._owner_authorized = auth.admin_guard(request)
        return StreamingResponse(
            operator_chat.stream(data),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    @app.get(prefix + "/chat/turns/{request_id}", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def get_turn(request_id: UUID):
        return operator_chat.visible_turn(operator_chat.current_turn(str(request_id), read_only=True))

    @app.get(
        prefix + "/chat/turns/{request_id}/inspection-image",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def inspection_image(request_id: UUID):
        return operator_chat.inspection_image(str(request_id))

    @app.get(
        prefix + "/chat/turns/{request_id}/voice-audio",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def voice_audio(request_id: str):
        return operator_chat.voice_audio(request_id)

    @app.get(
        prefix + "/chat/turns/{request_id}/artifact", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"]
    )
    async def cited_artifact(request_id: UUID):
        turn = operator_chat.visible_turn(operator_chat.current_turn(str(request_id), read_only=True))
        card = turn.get("card") or {}
        if card.get("type") != "history_artifact":
            raise HTTPException(404, "当前无法引用这份成果")
        return operator_chat.task_history.read(turn["task_reference"], card["data"])["delivery"]

    @app.post(
        prefix + "/chat/turns/{request_id}/cancel-video", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"]
    )
    async def cancel_video(request_id: UUID):
        return await operator_chat.update_video(str(request_id), resume=False)

    @app.post(
        prefix + "/chat/turns/{request_id}/resume-video", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"]
    )
    async def resume_video(request_id: UUID):
        return await operator_chat.update_video(str(request_id), resume=True)

    @app.post(
        prefix + "/chat/turns/{request_id}/stop-generation",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def stop_generation(request_id: UUID):
        return operator_chat.stop_generation(str(request_id))

    @app.post(
        prefix + "/chat/turns/{request_id}/confirm/{action}",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def confirm_control(
        request_id: UUID, action: Literal["start", "save", "live"], data: ControlConfirmation
    ):
        return await operator_chat.confirm_control(str(request_id), action, data)

    @app.post(
        prefix + "/chat/turns/{request_id}/control-confirm",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def confirm_control_batch(request_id: UUID, body: ControlConfirmRequest):
        return await operator_chat.confirm_control_batch(
            str(request_id), body.selected_op_ids, scope_override=body.scope_override,
        )

    @app.post(
        prefix + "/chat/turns/{request_id}/refresh-confirmation",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def refresh_confirmation(request_id: UUID):
        return await operator_chat.refresh_confirmation(str(request_id))

    @app.post(
        prefix + "/chat/turns/{request_id}/control-cancel",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def cancel_control_batch(request_id: UUID):
        return await _cancel_control_batch(operator_chat.dispatcher, str(request_id))

    register_voice_routes(app, runtime, require_admin, guards,
                          handoff=VoiceHandoff(operator_chat) if operator_chat else None)

    # --- Owner Memory (5) ---
    memory_prefix = prefix + "/memory"

    @app.post(memory_prefix + "/search", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def search_owner_memory(data: Search):
        return {"items": [citation(row) for row in private_rows(runtime, data.query, inspection=True)]}

    @app.post(memory_prefix + "/get", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def get_owner_memory(data: SourceLookup):
        memory = runtime.daily_memory
        scope = runtime.memory_organizer.scope()
        rows = memory.organized(scope, item_id=data.id) if memory.preference(scope)["enabled"] else []
        if not rows or rows[0]["status"] != "active" or not (row := memory.owner_projection(rows[0])):
            raise HTTPException(404, "当前没有可引用的这条记忆")
        if data.source_key and row["memory_kind"] == "private" and data.source_key != row["source"]["key"]:
            raise HTTPException(404, "该来源已被更正")
        if data.source_key and row["memory_kind"] != "private":
            hits = memory.lookup_source(scope, "operator", data.source_key)
            exact = next(
                (hit for hit in hits if hit["id"] == data.id and hit["source_key"] == data.source_key), None
            )
            if not exact:
                raise HTTPException(404, "当前没有可核对的这条来源")
            row = row | {"exact_source": exact}
        return voice_origin.attach(runtime.store, citation(row))

    @app.post(memory_prefix + "/validate", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def validate_owner_memory(data: MemoryUse):
        try:
            check_use(runtime, data)
        except MemoryChanged as error:
            raise HTTPException(409, str(error)) from error
        return {"valid": True}

    @app.post(memory_prefix + "/propose", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def propose_owner_memory(data: Proposal):
        _, source, stamp, target = build_memory_proposal(runtime, operator_chat, data)
        return {
            "text": source["text"],
            "stamp": stamp,
            **({"replaces": citation(target)} if target else {}),
            **({"machine_text": data.voice_origin.machine_text} if data.voice_origin else {}),
        }

    @app.post(memory_prefix + "/confirm", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def confirm_owner_memory(data: Confirmation):
        memory = runtime.daily_memory
        scope, source, stamp, target = build_memory_proposal(runtime, operator_chat, data)
        if data.stamp != stamp:
            raise HTTPException(409, "记忆设置已变化，请重新确认")
        if target:
            decision = MemorySuggestion(
                action="update", existing_id=target["id"], headline=data.text[:40], note=data.text, tags=[]
            )
            with memory_transaction(runtime.store.db):
                if not memory.save_organized(scope, source, decision, target):
                    raise HTTPException(412, "原偏好或来源已变化，请重新选择")
                hits = memory.lookup_source(scope, "operator", source["key"])
                if len(hits) != 1 or hits[0]["id"] != target["id"] or hits[0]["quote"] != data.text:
                    raise HTTPException(409, "新原话与其他条目冲突，更正尚未保存")
                if data.voice_origin:
                    voice_origin.save(runtime.store.db, target["id"], source["key"], data.voice_origin)
                return {"id": target["id"], "revision": hits[0]["revision"]}
        with memory_transaction(runtime.store.db):
            existing = memory.lookup_source(scope, "operator", source["key"])
            if not existing:
                decision = MemorySuggestion(
                    action="add", existing_id=None, headline=data.text[:40], note=data.text, tags=[]
                )
                if not memory.save_organized(scope, source, decision, None):
                    raise HTTPException(409, "该来源已撤回或无法核实")
                existing = memory.lookup_source(scope, "operator", source["key"])
            if not existing or existing[0]["quote"] != data.text:
                raise HTTPException(409, "来源已变化，请重新读取")
            if data.source == "turn":
                runtime.store.db.execute(
                    "UPDATE daily_highlights SET source_evidence=json_set(source_evidence,'$.owner_confirmed',1),"
                    "updated_at=? WHERE id=? AND owner_principal=? AND quote=? AND status='active' "
                    "AND json_extract(source_evidence,'$.memory_source.key')=? "
                    "AND json_extract(source_evidence,'$.owner_confirmed') IS NULL",
                    (time.time(), existing[0]["id"], memory.private_owner, data.text, source["key"]),
                )
            if data.voice_origin:
                voice_origin.save(runtime.store.db, existing[0]["id"], source["key"], data.voice_origin)
            return {"id": existing[0]["id"]}

    # --- Reply Selections (4) ---
    sel_prefix = prefix + "/reply-selections"

    @app.get(sel_prefix, dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def reply_selection_scope():
        account_id, character, version, _, _, epoch = runtime.tasks.scope()
        return {"account": account_id, "character": character, "version": version, "epoch": epoch}

    @app.post(sel_prefix, dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def create_reply_selection(body: ReplySelection):
        try:
            return runtime.reply_operations.select(body)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    @app.post(sel_prefix + "/{selection_id}/delegate", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def delegate_reply_selection(selection_id: UUID):
        identity = str(selection_id)
        row = runtime.tasks.store.one(
            "SELECT items FROM agent_reply_selections WHERE id=? AND scope=?",
            (identity, dump(runtime.tasks.scope())),
        )
        if not row:
            raise HTTPException(409, "选择已撤回或账号、角色授权已变化")
        count = len(json.loads(row["items"]))
        goal = f"处理我选定的 {count} 条回复（选择编号 {identity}）。只处理所选来源，逐条展示对象和正文，等我批准。"
        try:
            task = runtime.tasks.create(identity, goal, source_key=["reply_selection", identity])
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        return {"task_id": task["id"]}

    @app.delete(sel_prefix + "/{selection_id}", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def revoke_reply_selection(selection_id: UUID):
        deleted = runtime.tasks.store.execute(
            "DELETE FROM agent_reply_selections WHERE id=? AND scope=?",
            (str(selection_id), dump(runtime.tasks.scope())),
        )
        if not deleted.rowcount:
            raise HTTPException(404, "找不到这份选择")
        return {"revoked": True}

    # --- Always-On Background Goals (7) ---
    goals_prefix = prefix + "/goals"

    def _goal_runner() -> AlwaysOnGoalRunner:
        runner = getattr(runtime, "goals", None)
        if runner is None:
            runner = AlwaysOnGoalRunner(store)
            runtime.goals = runner
        return runner

    @app.get(goals_prefix, dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def list_always_on_goals(
        scope: GoalScope | None = None,
        domain: GoalDomain | None = None,
        status: GoalStatus | None = None,
        trigger: GoalTrigger | None = None,
        character_id: str | None = None,
        account_id: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
    ):
        runner = _goal_runner()
        statuses = (status,) if status is not None else None
        goals = runner.list_goals(
            account_id=account_id,
            character_id=character_id,
            scope=scope,
            domain=domain,
            statuses=statuses,
            trigger=trigger,
            limit=limit,
        )
        return {
            "goals": [goal.model_dump() for goal in goals],
            "active_summary": runner.active_summary_for_activity(
                account_id=account_id,
                character_id=character_id,
                scope=scope or "owner",
            ),
        }

    @app.post(goals_prefix, dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def create_always_on_goal(body: GoalCreate):
        runner = _goal_runner()
        default_acct = str(getattr(getattr(runtime, "account", None), "display_account_id", lambda: "")() or "")
        payload = body.model_copy(
            update={
                "character_id": body.character_id or str(runtime.character["id"]),
                "account_id": body.account_id or default_acct,
            }
        )
        try:
            goal = runner.create_goal(payload)
        except (GoalDepthError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from None
        return {"goal": goal.model_dump()}

    @app.post(goals_prefix + "/step", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def step_always_on_goals(body: GoalStepBody = Body(default_factory=GoalStepBody)):
        runner = _goal_runner()
        try:
            outcomes = await runner.step_due_goals(
                account_id=body.account_id,
                character_id=body.character_id,
                limit=body.limit,
            )
        except (GoalDepthError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from None
        return {"outcomes": outcomes}

    @app.post(goals_prefix + "/{goal_id}/pause", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def pause_always_on_goal(
        goal_id: str,
        body: GoalControlReason = Body(default_factory=GoalControlReason),
    ):
        try:
            goal = await GoalTaskControls(runtime, _goal_runner()).apply(goal_id, "pause", reason=body.reason)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"goal": goal.model_dump()}

    @app.post(goals_prefix + "/{goal_id}/resume", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def resume_always_on_goal(
        goal_id: str,
        body: GoalResumeBody = Body(default_factory=GoalResumeBody),
    ):
        try:
            goal = await GoalTaskControls(runtime, _goal_runner()).apply(goal_id, "resume", next_run_at=body.next_run_at)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"goal": goal.model_dump()}

    @app.post(goals_prefix + "/{goal_id}/approve", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def approve_always_on_goal(
        goal_id: str,
        body: GoalApproveBody = Body(default_factory=GoalApproveBody),
    ):
        try:
            goal = await GoalTaskControls(runtime, _goal_runner()).approve(
                goal_id,
                step_id=body.step_id,
                approved=body.approved,
                approved_by=body.approved_by,
                decision_note=body.decision_note,
                resume=body.resume,
            )
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"goal": goal.model_dump()}

    @app.post(goals_prefix + "/{goal_id}/cancel", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def cancel_always_on_goal(
        goal_id: str,
        body: GoalControlReason = Body(default_factory=GoalControlReason),
    ):
        try:
            goal = await GoalTaskControls(runtime, _goal_runner()).apply(goal_id, "cancel", reason=body.reason)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"goal": goal.model_dump()}

    return operator_chat
