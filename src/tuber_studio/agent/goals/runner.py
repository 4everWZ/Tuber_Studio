"""Always-On Background Goal Runner with depth<=1, T1/T2 approval gating, and backoff."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections import deque
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

from ...core.control_plane import RiskTier
from ..tasks.runtime import ACTIVE_TASK_EXECUTION
from .models import (
    AlwaysOnGoal,
    GoalCheckpoint,
    GoalCreate,
    GoalDomain,
    GoalPatch,
    GoalScope,
    GoalStatus,
    GoalStepRecord,
    GoalTrigger,
    assess_pre_execution_risk,
    higher_risk_tier,
    is_high_risk_action_name,
    matching_approval_receipt,
    normalize_execution_result,
)
from .store import AlwaysOnGoalStore, sanitize_goal_text

ACTIVE_GOAL_EXECUTION: ContextVar[str | None] = ContextVar("active_goal_execution", default=None)

GoalTaskExecutor = Callable[..., Any]
GoalEventSink = Callable[..., Any]


class GoalDepthError(ValueError):
    """Raised when goal dispatch attempts to exceed the two-layer flat depth<=1 limit."""


async def _invoke_callback(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke a sync or async callback while adapting cleanly to its accepted signature."""
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        has_varpos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
        pos_params = [
            p
            for p in params.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if not has_varpos and len(args) > len(pos_params):
            args = args[: len(pos_params)]
        if not has_varkw:
            kwargs = {k: v for k, v in kwargs.items() if k in params}
    except (TypeError, ValueError):
        pass
    outcome = fn(*args, **kwargs)
    if inspect.isawaitable(outcome):
        return await outcome
    return outcome


class AlwaysOnGoalRunner:
    """Executes due Always-On goals on scheduler/Heartbeat ticks with durable checkpoints."""

    def __init__(
        self,
        store: AlwaysOnGoalStore | Any,
        *,
        task_executor: GoalTaskExecutor | None = None,
        event_sink: GoalEventSink | None = None,
        clock: Callable[[], float] | None = None,
        max_goals_per_tick: int = 3,
        step_timeout_seconds: float = 30.0,
        default_account_id: str = "",
        default_character_id: str = "",
        max_event_history: int = 100,
    ) -> None:
        self.store = store if isinstance(store, AlwaysOnGoalStore) else AlwaysOnGoalStore(store)
        self.task_executor = task_executor
        self.event_sink = event_sink
        self._clock = clock or time.time
        self.max_goals_per_tick = max(1, int(max_goals_per_tick))
        self.step_timeout_seconds = max(0.1, float(step_timeout_seconds))
        self.default_account_id = default_account_id
        self.default_character_id = default_character_id
        self._in_flight: set[str] = set()
        self.task_controls = asyncio.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=max(10, int(max_event_history)))

    @staticmethod
    def _assert_depth_within_limit(*, checkpoint: GoalCheckpoint | None = None, metadata: dict[str, Any] | None = None) -> None:
        if ACTIVE_TASK_EXECUTION.get() is not None or ACTIVE_GOAL_EXECUTION.get() is not None:
            raise GoalDepthError("后台目标调度深度限制为 1，禁止嵌套派发子目标或子任务")
        if checkpoint is not None and checkpoint.depth > 1:
            raise GoalDepthError("目标检查点深度超过限制（max depth = 1）")
        if isinstance(metadata, dict) and metadata.get("depth") is not None:
            depth = metadata.get("depth")
            if not isinstance(depth, int) or isinstance(depth, bool) or depth > 1:
                raise GoalDepthError("目标元数据深度超过限制（max depth = 1）")

    def _emit_progress(
        self,
        goal: AlwaysOnGoal,
        *,
        action: str,
        status: str,
        summary: str = "",
        detail: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = {
            "id": f"goal:{goal.id}:{goal.checkpoint.step_index}:{action}",
            "tool": "always_on_goal",
            "action": action,
            "label": f"后台目标 · {goal.title[:28]}",
            "status": status,
            "summary": sanitize_goal_text(summary, max_len=160) or goal.title[:120],
            "detail": sanitize_goal_text(detail, max_len=240) or "",
            "data": {
                "event_type": "goal_progress",
                "goal_id": goal.id,
                "domain": goal.domain,
                "trigger": goal.trigger,
                "goal_status": goal.status,
                "step_index": goal.checkpoint.step_index,
                "risk_tier": goal.risk_tier,
                "account_id": goal.account_id,
                "character_id": goal.character_id,
                **(extra or {}),
            },
        }
        self._events.append(payload)
        if callable(self.event_sink):
            try:
                sig = inspect.signature(self.event_sink)
                pos = [
                    p
                    for p in sig.parameters.values()
                    if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                ]
                has_varpos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
                if has_varpos or len(pos) >= 2:
                    self.event_sink("tool_activity", payload)
                else:
                    self.event_sink({"event": "tool_activity", "payload": payload, **payload})
            except Exception:
                pass
        return payload

    def recent_events(self, *, goal_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Return recent SSE-compatible progress events emitted by this runner."""
        items = list(self._events)
        if goal_id is not None:
            items = [item for item in items if item.get("data", {}).get("goal_id") == goal_id]
        return list(reversed(items[-max(1, int(limit)) :]))

    def create_goal(self, data: GoalCreate | dict[str, Any], *, now: float | None = None) -> AlwaysOnGoal:
        """Validate and persist a new Always-On goal."""
        raw = data.model_dump() if isinstance(data, GoalCreate) else dict(data)
        if not raw.get("account_id") and self.default_account_id:
            raw["account_id"] = self.default_account_id
        if not raw.get("character_id") and self.default_character_id:
            raw["character_id"] = self.default_character_id
        model = GoalCreate.model_validate(raw)
        if model.checkpoint.depth > 1 or (isinstance(model.metadata.get("depth"), int) and model.metadata["depth"] > 1):
            raise GoalDepthError("目标派发深度限制为 1")
        current_now = float(self._clock()) if now is None else float(now)
        goal = self.store.create_goal(model, now=current_now)
        self._emit_progress(goal, action="goal_created", status="active", summary=f"已创建目标：{goal.title}")
        return goal

    def get_goal(
        self,
        goal_id: str,
        *,
        account_id: str | None = None,
        character_id: str | None = None,
    ) -> AlwaysOnGoal | None:
        return self.store.get_goal(goal_id, account_id=account_id, character_id=character_id)

    def list_goals(
        self,
        *,
        account_id: str | None = None,
        character_id: str | None = None,
        scope: GoalScope | None = None,
        domain: GoalDomain | None = None,
        statuses: Sequence[GoalStatus] | None = None,
        trigger: GoalTrigger | None = None,
        limit: int = 50,
    ) -> list[AlwaysOnGoal]:
        return self.store.list_goals(
            account_id=account_id,
            character_id=character_id,
            scope=scope,
            domain=domain,
            statuses=statuses,
            trigger=trigger,
            limit=limit,
        )

    def list_steps(self, goal_id: str, *, limit: int = 50) -> list[GoalStepRecord]:
        return self.store.list_steps(goal_id, limit=limit)

    def active_summary_for_activity(
        self,
        *,
        account_id: str | None = None,
        character_id: str | None = None,
        scope: GoalScope = "owner",
        statuses: Sequence[GoalStatus] | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Forward bounded, safe goal projections for activity cards and prompts."""
        return self.store.active_summary_for_activity(
            account_id=account_id,
            character_id=character_id,
            scope=scope,
            statuses=statuses,
            limit=limit,
        )

    def pause_goal(
        self,
        goal_id: str,
        *,
        reason: str = "",
        account_id: str | None = None,
        character_id: str | None = None,
        now: float | None = None,
        control_task: bool = False,
    ) -> AlwaysOnGoal:
        """Pause an active, waiting_approval, or already paused goal while preserving approval gates."""
        current_now = float(self._clock()) if now is None else float(now)
        existing = self.store.get_goal(goal_id, account_id=account_id, character_id=character_id)
        if existing is None:
            raise LookupError(f"找不到目标: {goal_id}")
        if existing.status in {"completed", "cancelled", "failed"}:
            raise ValueError(f"已终态的目标无法暂停: {existing.status}")
        if existing.status == "paused":
            return existing

        checkpoint = existing.checkpoint.model_copy(
            update={
                "notes": (reason.strip()[:1000] if reason.strip() else existing.checkpoint.notes),
                "state": {
                    **existing.checkpoint.state,
                    "_paused_from_status": existing.status,
                },
            }
        )
        updated = self.store.patch_goal(
            goal_id,
            GoalPatch(status="paused", checkpoint=checkpoint, pending_task_control="pause" if control_task else None),
            account_id=account_id,
            character_id=character_id,
            now=current_now,
            expected_statuses=("active", "waiting_approval", "paused"),
        )
        self._emit_progress(updated, action="goal_paused", status="paused", summary=reason or "目标已暂停")
        return updated

    def resume_goal(
        self,
        goal_id: str,
        *,
        next_run_at: float | None = None,
        account_id: str | None = None,
        character_id: str | None = None,
        now: float | None = None,
        control_task: bool = False,
    ) -> AlwaysOnGoal:
        """Resume a paused or failed goal without ever bypassing `waiting_approval`."""
        current_now = float(self._clock()) if now is None else float(now)
        existing = self.store.get_goal(goal_id, account_id=account_id, character_id=character_id)
        if existing is None:
            raise LookupError(f"找不到目标: {goal_id}")
        if existing.status == "waiting_approval":
            raise ValueError("等待审批的目标必须通过 approve_goal_step 审批后才能恢复")
        if existing.status in {"completed", "cancelled"}:
            raise ValueError(f"已结束的目标无法恢复: {existing.status}")
        if existing.status == "active":
            if next_run_at is not None:
                return self.store.patch_goal(
                    goal_id,
                    GoalPatch(next_run_at=next_run_at),
                    account_id=account_id,
                    character_id=character_id,
                    now=current_now,
                )
            return existing

        state = dict(existing.checkpoint.state)
        paused_from = state.pop("_paused_from_status", None)
        if existing.approval_payload is not None or paused_from == "waiting_approval":
            checkpoint = existing.checkpoint.model_copy(update={"state": state})
            restored = self.store.patch_goal(
                goal_id,
                GoalPatch(status="waiting_approval", checkpoint=checkpoint),
                account_id=account_id,
                character_id=character_id,
                now=current_now,
                expected_statuses=("paused",),
            )
            self._emit_progress(
                restored,
                action="goal_resumed",
                status="waiting_approval",
                summary="目标恢复为待审批状态",
            )
            return restored

        checkpoint = existing.checkpoint.model_copy(
            update={
                "state": state,
                "consecutive_failures": 0 if existing.status == "failed" else existing.checkpoint.consecutive_failures,
            }
        )
        due_at = current_now if next_run_at is None else float(next_run_at)
        if existing.trigger in {"event", "state_change"} and next_run_at is None and existing.next_run_at is None:
            patch = GoalPatch(
                status="active",
                checkpoint=checkpoint,
                clear_last_error=existing.status == "failed",
                pending_task_control="resume" if control_task else None,
            )
        else:
            patch = GoalPatch(
                status="active",
                checkpoint=checkpoint,
                next_run_at=due_at,
                clear_last_error=existing.status == "failed",
                pending_task_control="resume" if control_task else None,
            )
        updated = self.store.patch_goal(
            goal_id,
            patch,
            account_id=account_id,
            character_id=character_id,
            now=current_now,
            expected_statuses=("paused", "failed"),
        )
        self._emit_progress(updated, action="goal_resumed", status="active", summary="目标已恢复运行")
        return updated

    def approve_goal_step(
        self,
        goal_id: str,
        *,
        step_id: str | None = None,
        approved: bool = True,
        approved_by: str = "owner",
        decision_note: str = "",
        resume: bool = True,
        account_id: str | None = None,
        character_id: str | None = None,
        now: float | None = None,
        control_task: bool = False,
    ) -> AlwaysOnGoal:
        """Approve or reject a `waiting_approval` goal step and record an immutable receipt."""
        current_now = float(self._clock()) if now is None else float(now)
        existing = self.store.get_goal(goal_id, account_id=account_id, character_id=character_id)
        if existing is None:
            raise LookupError(f"找不到目标: {goal_id}")
        if existing.status != "waiting_approval":
            raise ValueError(f"目标当前不在等待审批状态: {existing.status}")

        payload = dict(existing.approval_payload or {})
        target_step_id = str(payload.get("step_id") or f"{goal_id}:step:{existing.checkpoint.step_index}")
        if step_id is not None and str(step_id) != target_step_id:
            raise ValueError("待审批步骤 ID 不匹配")

        expires_at = payload.get("expires_at")
        if expires_at is not None and float(expires_at) <= current_now:
            raise ValueError("审批请求已过期")

        step_index = int(payload.get("step_index") if payload.get("step_index") is not None else existing.checkpoint.step_index)
        action_name = str(payload.get("action") or "execute")
        risk_tier: RiskTier = str(payload.get("risk_tier") or existing.risk_tier or "T1")  # type: ignore[assignment]

        receipt = {
            "approval_id": str(payload.get("approval_id") or uuid4().hex[:12]),
            "step_id": target_step_id,
            "step_index": step_index,
            "action": action_name,
            "risk_tier": risk_tier,
            "decision": "approved" if approved else "rejected",
            "approved_by": str(approved_by or "owner")[:80],
            "note": str(decision_note or "")[:300],
            "decided_at": current_now,
        }

        if not approved:
            self.store.record_step(GoalStepRecord(
                id=target_step_id, goal_id=goal_id, step_index=step_index, action=action_name,
                status="rejected", risk_tier=risk_tier, approval_payload=payload,
                approval_receipt=receipt, error="审批已拒绝", created_at=current_now, updated_at=current_now,
            ))
            state = dict(existing.checkpoint.state)
            state.pop("_paused_from_status", None)
            checkpoint = existing.checkpoint.model_copy(update={
                "pending_action": None, "state": state,
                "notes": decision_note[:1000] if decision_note else "审批已拒绝",
            })
            updated = self.store.patch_goal(
                goal_id,
                GoalPatch(
                    status="paused", clear_next_run_at=True, clear_approval_payload=True,
                    last_error="审批已拒绝", checkpoint=checkpoint,
                ),
                account_id=account_id, character_id=character_id,
                now=current_now, expected_statuses=("waiting_approval",),
            )
            self._emit_progress(
                updated, action="goal_approval_rejected", status="paused",
                summary=f"已拒绝待审批操作：{action_name}", extra={"approval_receipt": receipt},
            )
            return updated

        receipts = [*existing.checkpoint.approved_receipts[-49:], receipt]
        state = dict(existing.checkpoint.state)
        state.pop("_paused_from_status", None)
        checkpoint = existing.checkpoint.model_copy(
            update={"approved_receipts": receipts, "pending_action": None, "state": state}
        )
        self.store.record_step(
            GoalStepRecord(
                id=target_step_id,
                goal_id=goal_id,
                step_index=step_index,
                action=action_name,
                status="approved",
                risk_tier=risk_tier,
                approval_payload=payload,
                approval_receipt=receipt,
                created_at=current_now,
                updated_at=current_now,
            )
        )
        next_status: GoalStatus = "active" if resume else "paused"
        patch_kwargs: dict[str, Any] = {
            "status": next_status,
            "clear_approval_payload": True,
            "clear_last_error": True,
            "checkpoint": checkpoint,
        }
        if resume:
            patch_kwargs["next_run_at"] = current_now
            if control_task:
                patch_kwargs["pending_task_control"] = "resume"
        else:
            patch_kwargs["clear_next_run_at"] = True
        updated = self.store.patch_goal(
            goal_id,
            GoalPatch(**patch_kwargs),
            account_id=account_id,
            character_id=character_id,
            now=current_now,
            expected_statuses=("waiting_approval",),
        )
        self._emit_progress(
            updated,
            action="goal_approved",
            status=next_status,
            summary=f"已批准操作：{action_name}",
            extra={"approval_receipt": receipt},
        )
        return updated

    def cancel_goal(
        self,
        goal_id: str,
        *,
        reason: str = "",
        account_id: str | None = None,
        character_id: str | None = None,
        now: float | None = None,
        control_task: bool = False,
    ) -> AlwaysOnGoal:
        """Cancel an open goal and clear pending run schedule and approvals."""
        current_now = float(self._clock()) if now is None else float(now)
        existing = self.store.get_goal(goal_id, account_id=account_id, character_id=character_id)
        if existing is None:
            raise LookupError(f"找不到目标: {goal_id}")
        if existing.status == "completed":
            raise ValueError("已完成的目标无法取消")
        if existing.status == "cancelled":
            return existing

        checkpoint = existing.checkpoint.model_copy(
            update={
                "pending_action": None,
                "notes": reason.strip()[:1000] if reason.strip() else existing.checkpoint.notes,
            }
        )
        updated = self.store.patch_goal(
            goal_id,
            GoalPatch(
                status="cancelled",
                clear_next_run_at=True,
                clear_approval_payload=True,
                checkpoint=checkpoint,
                pending_task_control="cancel" if control_task else None,
            ),
            account_id=account_id,
            character_id=character_id,
            now=current_now,
        )
        self._emit_progress(updated, action="goal_cancelled", status="cancelled", summary=reason or "目标已取消")
        return updated

    def trigger_event(
        self,
        event_kind: str,
        *,
        payload: dict[str, Any] | None = None,
        account_id: str | None = None,
        character_id: str | None = None,
        now: float | None = None,
    ) -> list[AlwaysOnGoal]:
        """Mark active `event`-triggered goals matching `event_kind` due for immediate stepping."""
        current_now = float(self._clock()) if now is None else float(now)
        candidates = self.store.list_goals(
            account_id=account_id,
            character_id=character_id,
            statuses=("active",),
            trigger="event",
            limit=100,
        )
        triggered: list[AlwaysOnGoal] = []
        for goal in candidates:
            expected_kind = goal.trigger_config.get("event_kind")
            if expected_kind not in (None, "", "*", event_kind):
                continue
            state = dict(goal.checkpoint.state)
            state["last_event"] = {
                "kind": event_kind,
                "payload": dict(payload or {}),
                "received_at": current_now,
            }
            checkpoint = goal.checkpoint.model_copy(update={"state": state})
            updated = self.store.patch_goal(
                goal.id,
                GoalPatch(checkpoint=checkpoint, next_run_at=current_now),
                now=current_now,
                expected_statuses=("active",),
            )
            triggered.append(updated)
            self._emit_progress(
                updated,
                action="goal_event_triggered",
                status="active",
                summary=f"事件触发：{event_kind}",
            )
        return triggered

    def notify_state_change(
        self,
        state_key: str,
        new_value: Any,
        *,
        account_id: str | None = None,
        character_id: str | None = None,
        now: float | None = None,
    ) -> list[AlwaysOnGoal]:
        """Trigger active `state_change` goals when their watched state changes."""
        current_now = float(self._clock()) if now is None else float(now)
        candidates = self.store.list_goals(
            account_id=account_id,
            character_id=character_id,
            statuses=("active",),
            trigger="state_change",
            limit=100,
        )
        triggered: list[AlwaysOnGoal] = []
        for goal in candidates:
            watched_key = goal.trigger_config.get("state_key")
            if watched_key != state_key:
                continue
            if "expected_value" in goal.trigger_config and goal.trigger_config["expected_value"] != new_value:
                continue
            prev_sentinel = object()
            prev_value = goal.checkpoint.state.get("last_observed_value", prev_sentinel)
            if prev_value is not prev_sentinel and prev_value == new_value:
                continue
            state = dict(goal.checkpoint.state)
            state["last_observed_value"] = new_value
            state["last_state_change_at"] = current_now
            checkpoint = goal.checkpoint.model_copy(update={"state": state})
            updated = self.store.patch_goal(
                goal.id,
                GoalPatch(checkpoint=checkpoint, next_run_at=current_now),
                now=current_now,
                expected_statuses=("active",),
            )
            triggered.append(updated)
            self._emit_progress(
                updated,
                action="goal_state_triggered",
                status="active",
                summary=f"状态变更触发：{state_key}",
            )
        return triggered

    def _enter_waiting_approval(
        self,
        goal: AlwaysOnGoal,
        *,
        step_id: str,
        step_index: int,
        risk_tier: RiskTier,
        action: str,
        approval_details: dict[str, Any],
        checkpoint: GoalCheckpoint,
        now: float,
    ) -> AlwaysOnGoal:
        approval_payload = {
            "approval_id": str(approval_details.get("approval_id") or uuid4().hex[:12]),
            "step_id": step_id,
            "step_index": step_index,
            "risk_tier": risk_tier,
            "action": action,
            "summary": str(approval_details.get("summary") or f"需审批：{goal.title}")[:300],
            "reason": str(approval_details.get("reason") or f"高风险或外部动作（{risk_tier}）需人工确认")[:300],
            "requested_at": now,
        }
        for optional_key in ("target", "preview", "expires_at"):
            if approval_details.get(optional_key) is not None:
                approval_payload[optional_key] = approval_details[optional_key]

        next_checkpoint = checkpoint.model_copy(
            update={
                "step_index": step_index,
                "last_step_id": step_id,
                "pending_action": {"action": action, "risk_tier": risk_tier, "step_id": step_id},
            }
        )
        self.store.record_step(
            GoalStepRecord(
                id=step_id, goal_id=goal.id, step_index=step_index, action=action,
                status="waiting_approval", risk_tier=risk_tier,
                approval_payload=approval_payload, created_at=now, updated_at=now,
            )
        )
        updated = self.store.patch_goal(
            goal.id,
            GoalPatch(
                status="waiting_approval",
                risk_tier=higher_risk_tier(goal.risk_tier, risk_tier),
                clear_next_run_at=True,
                last_run_at=now,
                approval_payload=approval_payload,
                checkpoint=next_checkpoint,
            ),
            now=now,
            expected_statuses=("active",),
        )
        self._emit_progress(
            updated,
            action="goal_waiting_approval",
            status="waiting_approval",
            summary=approval_payload["summary"],
            detail=approval_payload["reason"],
            extra={"approval_payload": approval_payload},
        )
        return updated

    def _record_step_failure(
        self, goal: AlwaysOnGoal, *, step_id: str, action: str, error_text: str, now: float
    ) -> AlwaysOnGoal:
        safe_error = sanitize_goal_text(error_text, max_len=240) or "执行失败"
        failures = goal.checkpoint.consecutive_failures + 1
        attempts = goal.checkpoint.attempts + 1
        checkpoint = goal.checkpoint.model_copy(
            update={"attempts": attempts, "consecutive_failures": failures, "last_step_id": step_id}
        )
        self.store.record_step(GoalStepRecord(
            id=step_id, goal_id=goal.id, step_index=goal.checkpoint.step_index, action=action,
            status="failed", risk_tier=goal.risk_tier, error=safe_error, created_at=now, updated_at=now,
        ))
        if failures > goal.max_retries:
            next_status: GoalStatus = "paused" if goal.trigger_config.get("pause_on_failure") else "failed"
            updated = self.store.patch_goal(
                goal.id,
                GoalPatch(
                    status=next_status, clear_next_run_at=True, last_run_at=now,
                    last_error=safe_error, checkpoint=checkpoint,
                ),
                now=now,
            )
            self._emit_progress(
                updated, action="goal_failed", status=next_status,
                summary=f"目标重试耗尽：{safe_error}",
                extra={"attempts": attempts, "consecutive_failures": failures},
            )
            return updated

        max_delay = goal.backoff_max_seconds if goal.backoff_max_seconds > 0 else goal.backoff_base_seconds
        delay = min(max_delay, goal.backoff_base_seconds * (2 ** max(0, failures - 1)))
        next_due = now + max(0.0, delay)
        updated = self.store.patch_goal(
            goal.id,
            GoalPatch(
                status="active", next_run_at=next_due, last_run_at=now,
                last_error=safe_error, checkpoint=checkpoint,
            ),
            now=now,
        )
        self._emit_progress(
            updated, action="goal_backoff", status="active",
            summary=f"步骤失败，已安排退避重试（+{round(delay, 1)}s）", detail=safe_error,
            extra={"next_run_at": next_due, "consecutive_failures": failures},
        )
        return updated

    async def step_due_goals(
        self,
        *,
        now: float | None = None,
        account_id: str | None = None,
        character_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Execute up to `limit` due active goals with depth<=1, approval gating, and backoff."""
        self._assert_depth_within_limit()
        current_now = float(self._clock()) if now is None else float(now)
        batch_limit = self.max_goals_per_tick if limit is None else max(1, int(limit))
        due_goals = self.store.list_due_goals(
            current_now, account_id=account_id, character_id=character_id, limit=batch_limit,
        )
        outcomes: list[dict[str, Any]] = []
        for goal in due_goals:
            if goal.id in self._in_flight:
                continue
            current = self.store.get_goal(goal.id)
            if current is None or current.status != "active" or current.pending_task_control or current.updated_at != goal.updated_at:
                continue
            outcomes.append(await self._step_single_goal(goal, current_now))
        return outcomes

    async def _step_single_goal(self, goal: AlwaysOnGoal, now: float) -> dict[str, Any]:
        self._assert_depth_within_limit(checkpoint=goal.checkpoint, metadata=goal.metadata)
        self._in_flight.add(goal.id)
        token = ACTIVE_GOAL_EXECUTION.set(goal.id)
        step_id = f"{goal.id}:step:{goal.checkpoint.step_index}:{goal.checkpoint.attempts}"
        try:
            approval_receipt = matching_approval_receipt(goal, now=now)
            needs_approval, gate_tier, gate_action, gate_details = assess_pre_execution_risk(goal)
            if needs_approval and approval_receipt is None:
                updated = self._enter_waiting_approval(
                    goal, step_id=step_id, step_index=goal.checkpoint.step_index,
                    risk_tier=gate_tier, action=gate_action, approval_details=gate_details,
                    checkpoint=goal.checkpoint, now=now,
                )
                return {"goal_id": updated.id, "status": updated.status, "step_id": step_id, "gated": True}

            if self.task_executor is None:
                updated = self._record_step_failure(
                    goal, step_id=step_id, action=gate_action, error_text="未配置后台任务执行器", now=now,
                )
                return {"goal_id": updated.id, "status": updated.status, "step_id": step_id, "error": updated.last_error}

            self._emit_progress(
                goal, action="goal_step_started", status="running",
                summary=f"推进目标步骤 #{goal.checkpoint.step_index + 1}",
            )
            try:
                async with asyncio.timeout(self.step_timeout_seconds):
                    raw_result = await _invoke_callback(
                        self.task_executor, goal, goal.checkpoint, approval=approval_receipt,
                    )
                result = normalize_execution_result(raw_result)
            except Exception as exc:
                current = self.store.get_goal(goal.id)
                if current is None or current.status != "active" or current.pending_task_control or current.updated_at != goal.updated_at:
                    return {"goal_id": goal.id, "status": current.status if current else "missing"}
                updated = self._record_step_failure(
                    goal, step_id=step_id, action=gate_action,
                    error_text=f"{type(exc).__name__}: {exc}", now=now,
                )
                return {"goal_id": updated.id, "status": updated.status, "step_id": step_id, "error": updated.last_error}

            current = self.store.get_goal(goal.id)
            if current is None or current.status != "active" or current.pending_task_control or current.updated_at != goal.updated_at:
                return {"goal_id": goal.id, "status": current.status if current else "missing"}

            # Merge checkpoint updates safely while keeping depth <= 1 and tracking consumed approvals.
            base_ckpt = goal.checkpoint
            if isinstance(result.checkpoint, GoalCheckpoint):
                merged_ckpt = result.checkpoint
            elif isinstance(result.checkpoint, dict):
                merged_ckpt = GoalCheckpoint.model_validate({**base_ckpt.model_dump(), **result.checkpoint})
            else:
                merged_ckpt = base_ckpt

            if merged_ckpt.depth > 1:
                raise GoalDepthError("目标检查点深度超过限制（max depth = 1）")

            merged_state = dict(merged_ckpt.state)
            if result.state_patch:
                merged_state.update(result.state_patch)
            next_cursor = result.cursor if result.cursor is not None else merged_ckpt.cursor
            result_step_id = result.step_id or step_id

            if result.status == "blocked":
                next_ckpt = merged_ckpt.model_copy(update={"state": merged_state, "cursor": next_cursor})
                self.store.record_step(GoalStepRecord(
                    id=result_step_id, goal_id=goal.id, step_index=base_ckpt.step_index,
                    action=result.action, status="pending", risk_tier=result.risk_tier,
                    output_payload=result.output, created_at=now, updated_at=now,
                ))
                updated = self.store.patch_goal(goal.id, GoalPatch(
                    checkpoint=next_ckpt, next_run_at=result.next_run_at or now + 30,
                    last_run_at=now, last_error=result.summary[:1000] or None,
                ), now=now, expected_statuses=("active",))
                return {"goal_id": updated.id, "status": "blocked", "step_id": result_step_id,
                        "reason": result.summary}

            if approval_receipt is not None and approval_receipt.get("approval_id"):
                consumed = list(merged_state.get("_consumed_approval_ids", []))
                aid = str(approval_receipt["approval_id"])
                if aid not in consumed:
                    consumed.append(aid)
                merged_state["_consumed_approval_ids"] = consumed[-50:]

            # Enforce post-execution T1/T2 approval gating if executor surfaced risky action without receipt.
            exec_risky = bool(
                result.status in {"waiting_approval", "awaiting_approval"}
                or result.requires_approval
                or result.approval_payload is not None
                or result.external_publication
                or result.irreversible
                or result.high_risk
                or result.risk_tier in {"T1", "T2"}
                or is_high_risk_action_name(result.action)
            )
            if exec_risky and (
                result.status in {"waiting_approval", "awaiting_approval"}
                or result.requires_approval
                or approval_receipt is None
            ):
                eff_tier = higher_risk_tier(
                    result.risk_tier,
                    "T2" if (result.external_publication or result.irreversible or is_high_risk_action_name(result.action)) else "T1",
                )
                ckpt_for_gate = merged_ckpt.model_copy(
                    update={
                        "cursor": next_cursor,
                        "state": merged_state,
                        "attempts": base_ckpt.attempts + 1,
                        "consecutive_failures": 0,
                    }
                )
                details = dict(result.approval_payload or {})
                details.setdefault("summary", result.summary or f"需审批：{result.action}")
                details.setdefault("reason", f"检测到 {eff_tier} 级动作，需确认后继续")
                updated = self._enter_waiting_approval(
                    goal,
                    step_id=result_step_id,
                    step_index=ckpt_for_gate.step_index,
                    risk_tier=eff_tier,
                    action=str(details.get("action") or result.action),
                    approval_details=details,
                    checkpoint=ckpt_for_gate,
                    now=now,
                )
                return {"goal_id": updated.id, "status": updated.status, "step_id": result_step_id, "gated": True}

            if result.status == "failed":
                updated = self._record_step_failure(
                    goal,
                    step_id=result_step_id,
                    action=result.action,
                    error_text=result.error or result.summary or "任务步骤返回失败",
                    now=now,
                )
                return {"goal_id": updated.id, "status": updated.status, "step_id": result_step_id, "error": updated.last_error}

            completed_list = list(merged_ckpt.completed_steps)
            if result_step_id not in completed_list:
                completed_list.append(result_step_id)
            completed_list = completed_list[-200:]

            next_step_index = (
                merged_ckpt.step_index
                if merged_ckpt.step_index > base_ckpt.step_index
                else base_ckpt.step_index + 1
            )
            next_ckpt = merged_ckpt.model_copy(
                update={
                    "step_index": next_step_index,
                    "cursor": next_cursor,
                    "last_step_id": result_step_id,
                    "completed_steps": completed_list,
                    "pending_action": None,
                    "state": merged_state,
                    "attempts": base_ckpt.attempts + 1,
                    "consecutive_failures": 0,
                }
            )
            self.store.record_step(
                GoalStepRecord(
                    id=result_step_id,
                    goal_id=goal.id,
                    step_index=base_ckpt.step_index,
                    action=result.action,
                    status="completed",
                    risk_tier=result.risk_tier,
                    output_payload=result.output,
                    approval_receipt=approval_receipt,
                    created_at=now,
                    updated_at=now,
                )
            )

            recurring = bool(goal.trigger == "schedule" and goal.trigger_config.get("recurring"))
            if result.status == "paused":
                patch = GoalPatch(
                    status="paused",
                    clear_next_run_at=True,
                    last_run_at=now,
                    clear_last_error=True,
                    checkpoint=next_ckpt,
                )
            elif result.status == "continue" or recurring:
                interval = float(goal.trigger_config.get("interval_seconds") or 0.0)
                if result.next_run_at is not None:
                    next_due: float | None = float(result.next_run_at)
                elif goal.trigger == "schedule" and interval > 0:
                    next_due = now + interval
                elif goal.trigger in {"event", "state_change"} and goal.trigger_config.get("wait_for_next_event"):
                    next_due = None
                else:
                    next_due = now
                patch = GoalPatch(
                    status="active",
                    next_run_at=next_due,
                    clear_next_run_at=next_due is None,
                    last_run_at=now,
                    clear_last_error=True,
                    checkpoint=next_ckpt,
                )
            else:
                patch = GoalPatch(
                    status="completed",
                    clear_next_run_at=True,
                    last_run_at=now,
                    clear_last_error=True,
                    checkpoint=next_ckpt,
                )

            updated = self.store.patch_goal(goal.id, patch, now=now)
            evt_action = "goal_completed" if updated.status == "completed" else "goal_step_completed"
            self._emit_progress(
                updated,
                action=evt_action,
                status=updated.status,
                summary=result.summary or (f"已完成：{updated.title}" if updated.status == "completed" else "步骤完成"),
                extra={"step_id": result_step_id},
            )
            return {"goal_id": updated.id, "status": updated.status, "step_id": result_step_id}
        finally:
            ACTIVE_GOAL_EXECUTION.reset(token)
            self._in_flight.discard(goal.id)
