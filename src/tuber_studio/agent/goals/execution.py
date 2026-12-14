"""Adapt durable goals to the existing owner task and research services."""

from __future__ import annotations

import json
import time
from uuid import NAMESPACE_URL, uuid5

from .models import GoalExecutionResult


def goal_task_id(goal):
    return str(goal.checkpoint.state.get("task_id") or uuid5(
        NAMESPACE_URL, f"tuber-studio:goal:{goal.id}:{goal.checkpoint.step_index}"))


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
        task = tasks.executable(task_id)
        if task is None:
            # A UUID collision or an old task under another authority must never be reused.
            if tasks.store.one("SELECT id FROM agent_tasks WHERE id=?", (task_id,)):
                return GoalExecutionResult(status="failed", error="原委派任务的执行授权已变化。")
            text = goal.title + ("\n" + goal.description if goal.description else "")
            task = tasks.create(task_id, text, source_key=f"always_on_goal:{goal.id}")
        source = json.loads(task.get("source_key") or "null")
        if not isinstance(source, list) or not source or source[0] != f"always_on_goal:{goal.id}":
            return GoalExecutionResult(status="failed", error="委派任务与目标来源不一致。")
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
