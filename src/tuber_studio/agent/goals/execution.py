"""Adapt durable goals to the existing owner task and research services."""

from __future__ import annotations

import json
import time
from uuid import NAMESPACE_URL, uuid5

from .models import GoalExecutionResult, GoalPatch

_TASK_TERMINAL = frozenset({"completed", "failed", "cancelled"})


def goal_task_id(goal):
    return str(goal.checkpoint.state.get("task_id") or uuid5(
        NAMESPACE_URL, f"tuber-studio:goal:{goal.id}:{goal.checkpoint.step_index}"))


def _goal_task_source(goal):
    return f"always_on_goal:{goal.id}"


def _bound_task(tasks, goal, task_id):
    task = tasks.executable(task_id)
    if task is None:
        if tasks.store.one("SELECT id FROM agent_tasks WHERE id=?", (task_id,)):
            raise ValueError("委派任务的执行授权已变化")
        return None
    source = json.loads(task.get("source_key") or "null")
    if not isinstance(source, list) or not source or source[0] != _goal_task_source(goal):
        raise ValueError("委派任务与目标来源不一致")
    return task


class GoalExecutionService:
    def __init__(self, runtime):
        self.runtime = runtime

    async def execute(self, goal, checkpoint, approval=None):
        del approval  # Domain task approvals remain bound to their original task.
        runtime = self.runtime
        if goal.scope != "owner":
            return GoalExecutionResult(status="failed", error="公开目标尚未接入有来源约束的执行器。")
        tasks = getattr(runtime, "tasks", None)
        if tasks is None:
            return GoalExecutionResult(status="failed", error="后台任务服务不可用。")
        scope = tasks.scope()
        if len(scope) < 3 or str(scope[0] or "") != goal.account_id or str(scope[1]) != goal.character_id:
            return GoalExecutionResult(status="failed", error="目标账号或角色与当前执行授权不一致。")
        current = runtime.goals.get_goal(goal.id)
        if current is None or current.status != "active" or current.pending_task_control or current.updated_at != goal.updated_at:
            return GoalExecutionResult(status="blocked", summary="目标控制已变化")
        if goal.domain == "research" and goal.metadata.get("query"):
            heartbeat = getattr(runtime, "heartbeat", None)
            if heartbeat is None:
                return GoalExecutionResult(status="failed", error="公开资料检索服务不可用。")
            result = await heartbeat.research_topic(str(goal.metadata["query"]),
                character_id=goal.character_id, account_id=goal.account_id)
            if not result.get("ok") or not result.get("sources"):
                return GoalExecutionResult(status="failed", action="research_topic",
                    error="未取得可用的公开资料，调研尚未完成。")
            return GoalExecutionResult(status="completed", action="research_topic",
                summary=result.get("summary") or "已取得公开资料。",
                output={"sources": result["sources"]})

        task_id = goal_task_id(goal)
        try:
            task = _bound_task(tasks, goal, task_id)
        except ValueError as error:
            return GoalExecutionResult(status="failed", error=str(error))
        if task is None:
            text = goal.title + ("\n" + goal.description if goal.description else "")
            task = tasks.create(task_id, text, source_key=_goal_task_source(goal))
        view = tasks.view(task)
        status = view["status"]
        state = {"task_id": task_id}
        output = {"task_id": task_id, "task_status": status}
        if status == "completed":
            if not str(view.get("message") or "").strip():
                return GoalExecutionResult(status="failed", action="delegated_task",
                    error="委派任务没有可交付成果。")
            return GoalExecutionResult(status="completed", action="delegated_task", state_patch={"task_id": None},
                summary="委派任务已交付。", output=output | {"delivery": view["message"]})
        if status in {"failed", "cancelled"}:
            return GoalExecutionResult(status="failed", action="delegated_task",
                error=str(view.get("message") or "委派任务未完成。"))
        labels = {"awaiting_approval": "委派任务等待原任务审批。", "needs_input": "委派任务需要号主补充信息。",
                  "paused": "委派任务已暂停。"}
        return GoalExecutionResult(status="blocked", action="delegated_task", state_patch=state,
            summary=labels.get(status, "委派任务仍在执行或等待资源。"), output=output,
            next_run_at=time.time() + 30)


class GoalTaskControls:
    """Settle durable goal controls against the exact delegated task and its current revision."""

    def __init__(self, runtime, runner=None):
        self.runtime = runtime
        self.runner = runner or runtime.goals

    async def apply(self, goal_id, action, *, reason="", next_run_at=None):
        async with self.runner.task_controls:
            existing = self.runner.get_goal(goal_id)
            if existing is None:
                raise LookupError(goal_id)
            if action == "resume":
                if existing.pending_task_control == "pause":
                    existing = await self._settle(existing)
                    if existing.pending_task_control:
                        raise ValueError("原任务正在暂停，待原步骤处理完毕后恢复")
                goal = self.runner.resume_goal(goal_id, next_run_at=next_run_at, control_task=True)
            elif action == "pause":
                goal = self.runner.pause_goal(goal_id, reason=reason, control_task=True)
            elif action == "cancel":
                goal = self.runner.cancel_goal(goal_id, reason=reason, control_task=True)
            else:
                raise ValueError("未知的目标控制")
            stop_action = action if action in {"pause", "cancel"} else None
            return await self._settle(goal, retry_action=stop_action)

    async def approve(self, goal_id, **decision):
        async with self.runner.task_controls:
            goal = self.runner.approve_goal_step(goal_id, control_task=True, **decision)
            return await self._settle(goal)

    async def reconcile(self, account_id, character_id):
        async with self.runner.task_controls:
            for goal in self.runner.store.pending_task_controls(account_id, character_id):
                await self._settle(goal)

    async def _settle(self, goal, *, retry_action=None):
        action = goal.pending_task_control or retry_action
        if not action:
            return goal
        tasks = getattr(self.runtime, "tasks", None)
        if tasks is None:
            return goal
        scope = tasks.scope()
        if len(scope) < 3 or str(scope[0] or "") != goal.account_id or str(scope[1]) != goal.character_id:
            return goal
        identity, owner = goal_task_id(goal), _goal_task_source(goal)
        try:
            task = _bound_task(tasks, goal, identity)
            if not goal.pending_task_control:
                if self._settled(tasks, task, action, owner):
                    return goal
                goal = self.runner.store.patch_goal(
                    goal.id, GoalPatch(pending_task_control=action), expected_statuses=(goal.status,),
                )
            for _ in range(3):
                if self._settled(tasks, task, action, owner):
                    break
                pending = json.loads(task.get("pending_control") or "null")
                if pending and pending.get("status") == "cancelled":
                    return goal  # TaskRuntime will reconcile the original submission.
                if action == "pause" and tasks.pause_owner(task) == owner:
                    return goal  # Its accepted pause is waiting at a safe task boundary.
                previous = task["revision"], task["updated"]
                try:
                    await tasks.control(identity, task["revision"], action, pause_owner=owner)
                except ValueError:
                    current = _bound_task(tasks, goal, identity)
                    if current and (current["revision"], current["updated"]) == previous:
                        return goal  # A domain refusal, rather than a stale-revision conflict.
                    task = current
                else:
                    task = _bound_task(tasks, goal, identity)
            if self._settled(tasks, task, action, owner):
                return self.runner.store.patch_goal(goal.id, GoalPatch(clear_pending_task_control=True))
        except (LookupError, ValueError):
            return goal  # Keep durable intent when authority or exact task binding cannot be proved.
        return goal

    @staticmethod
    def _settled(tasks, task, action, owner):
        if task is None or task["status"] in _TASK_TERMINAL:
            return True
        if action == "pause":
            return task["status"] == "paused"
        if action == "resume":
            return tasks.pause_owner(task) != owner
        return False
