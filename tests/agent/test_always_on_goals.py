"""Tests for Always-On Background Goal Engine (models, SQLite store, runner, safety invariants)."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from pydantic import ValidationError

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.goals import (
    AlwaysOnGoalRunner,
    AlwaysOnGoalStore,
    GoalCheckpoint,
    GoalCreate,
    GoalDepthError,
)
from tuber_studio.agent.goals.execution import GoalTaskControls
from tuber_studio.agent.tasks.identity import TaskIdentity
from tuber_studio.agent.tasks.runtime import ACTIVE_TASK_EXECUTION, TaskRuntime
from tuber_studio.app import create_app
from tuber_studio.core.store import Store


async def test_production_goal_executor_waits_for_its_durable_task(runtime):
    scope = ["acct", runtime.character["id"], runtime.character["version"], None]
    runtime.tasks = TaskRuntime(runtime.store, lambda: scope, lambda *args: None)
    goal = runtime.goals.create_goal(GoalCreate(account_id="acct", character_id=scope[1],
        domain="creative", title="整理一份创作提纲"))
    outcome = await runtime.goals.step_due_goals()
    assert outcome[0]["status"] == "blocked"
    saved = runtime.goals.get_goal(goal.id)
    task_id = saved.checkpoint.state["task_id"]
    assert saved.checkpoint.step_index == 0
    task = runtime.tasks.executable(task_id)
    assert task["status"] == "queued"
    runtime.store.execute("UPDATE agent_tasks SET status='awaiting_approval' WHERE id=?", (task_id,))
    await runtime.goals.step_due_goals(now=saved.next_run_at + 1)
    assert runtime.goals.get_goal(goal.id).status == "active"
    assert runtime.store.one("SELECT count(*) AS n FROM agent_tasks")["n"] == 1
    runtime.store.execute("UPDATE agent_tasks SET status='completed',message=? WHERE id=?", ("实际交付的提纲", task_id))
    saved = runtime.goals.get_goal(goal.id)
    await runtime.goals.step_due_goals(now=saved.next_run_at + 1)
    # The task runtime verifies its own receipts; a forged completed row is not a delivery.
    assert runtime.goals.get_goal(goal.id).status != "completed"


async def test_production_research_failure_is_not_success(runtime, monkeypatch):
    runtime.tasks = TaskRuntime(runtime.store, lambda: ["acct", runtime.character["id"], 1, None], lambda *args: None)
    async def empty(*args, **kwargs):
        return {"ok": False, "sources": []}
    monkeypatch.setattr(runtime.heartbeat, "research_topic", empty)
    goal = runtime.goals.create_goal(GoalCreate(account_id="acct", character_id=runtime.character["id"],
        domain="research", title="查证", metadata={"query": "topic"}, max_retries=0))
    await runtime.goals.step_due_goals()
    assert runtime.goals.get_goal(goal.id).status == "failed"


async def _goal_and_task(runtime, scope):
    tasks = runtime.tasks = TaskRuntime(runtime.store, lambda: scope, lambda *args: None)
    goal = runtime.goals.create_goal(GoalCreate(
        account_id=scope[0], character_id=scope[1], domain="creative", title="整理纸鲸手稿",
    ))
    await runtime.goals.step_due_goals()
    goal = runtime.goals.get_goal(goal.id)
    return goal, tasks, goal.checkpoint.state["task_id"]


async def test_goal_route_retries_a_stale_task_revision_and_preserves_pause_ownership(settings, monkeypatch):
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    scope = ["acct", runtime.character["id"], runtime.character["version"], None]
    goal, tasks, task_id = await _goal_and_task(runtime, scope)
    control = tasks.control
    attempts = []

    async def concurrent(identity, revision, action, **kwargs):
        attempts.append((identity, revision, action))
        if len(attempts) == 1:
            runtime.store.execute("UPDATE agent_tasks SET revision=revision+1 WHERE id=?", (identity,))
        return await control(identity, revision, action, **kwargs)

    monkeypatch.setattr(tasks, "control", concurrent)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://127.0.0.1",
        headers={"Authorization": f"Bearer {settings.admin_token}"},
    ) as client:
        response = await client.post(f"/api/v1/agent/goals/{goal.id}/pause")
        assert response.status_code == 200
        saved = response.json()["goal"]
        assert saved["status"] == "paused" and saved["pending_task_control"] is None
        assert attempts == [(task_id, 1, "pause"), (task_id, 2, "pause")]
        child = tasks.executable(task_id)
        assert child["status"] == "paused" and tasks.pause_owner(child) == f"always_on_goal:{goal.id}"
        with pytest.raises(ValueError, match="从原目标恢复"):
            await tasks.control(task_id, 2, "resume")

        response = await client.post(f"/api/v1/agent/goals/{goal.id}/resume")
        assert response.status_code == 200
        assert response.json()["goal"]["status"] == "active" and tasks.executable(task_id)["status"] == "queued"
        assert runtime.store.one("SELECT COUNT(*) AS total FROM agent_tasks")["total"] == 1


async def test_goal_cancel_recovers_after_restart_and_never_resumes_a_cancelled_child(runtime, monkeypatch):
    scope = ["acct", runtime.character["id"], runtime.character["version"], None]
    goal, tasks, task_id = await _goal_and_task(runtime, scope)
    controls = GoalTaskControls(runtime)
    paused = await controls.apply(goal.id, "pause")
    assert paused.status == "paused" and tasks.executable(task_id)["status"] == "paused"

    async def temporarily_unavailable(*args, **kwargs):
        raise ValueError("原任务正在提交检查点")

    monkeypatch.setattr(tasks, "control", temporarily_unavailable)
    cancelled = await controls.apply(goal.id, "cancel")
    assert cancelled.status == "cancelled" and cancelled.pending_task_control == "cancel"
    with pytest.raises(ValueError, match="无法恢复"):
        await controls.apply(goal.id, "resume")
    assert tasks.executable(task_id)["status"] == "paused"

    runtime.goals = AlwaysOnGoalRunner(runtime.store)
    runtime.tasks = TaskRuntime(runtime.store, lambda: scope, lambda *args: None)
    scope[0] = "other"
    await runtime.reconcile_goal_task_controls("other", scope[1])
    assert runtime.goals.get_goal(goal.id).pending_task_control == "cancel"
    scope[0] = "acct"
    await runtime.reconcile_goal_task_controls(*scope[:2])
    assert runtime.goals.get_goal(goal.id).pending_task_control is None
    assert runtime.tasks.executable(task_id)["status"] == "cancelled"


async def test_goal_resume_keeps_independently_paused_task_and_original_approval_gate(runtime):
    scope = ["acct", runtime.character["id"], runtime.character["version"], None]
    goal, tasks, task_id = await _goal_and_task(runtime, scope)
    controls = GoalTaskControls(runtime)
    child = tasks.executable(task_id)
    await tasks.control(task_id, child["revision"], "pause")
    await controls.apply(goal.id, "pause")
    await controls.apply(goal.id, "resume")
    assert tasks.executable(task_id)["status"] == "paused"
    assert tasks.pause_owner(tasks.executable(task_id)) is None

    gated = runtime.goals.create_goal(GoalCreate(
        account_id=scope[0], character_id=scope[1], domain="creative", risk_tier="T1", title="等待号主审批",
    ))
    await runtime.goals.step_due_goals()
    await controls.apply(gated.id, "pause")
    resumed = await controls.apply(gated.id, "resume")
    assert resumed.status == "waiting_approval" and resumed.approval_payload
    assert resumed.pending_task_control is None


async def test_goal_checks_task_ownership_again_after_conflicting_revision(runtime, monkeypatch):
    scope = ["acct", runtime.character["id"], runtime.character["version"], None]
    goal, tasks, task_id = await _goal_and_task(runtime, scope)
    control = tasks.control
    attempts = []

    async def changed_binding(identity, revision, action, **kwargs):
        attempts.append(action)
        runtime.store.execute(
            "UPDATE agent_tasks SET revision=revision+1,source_key=? WHERE id=?", ('["unrelated-task"]', identity),
        )
        return await control(identity, revision, action, **kwargs)

    monkeypatch.setattr(tasks, "control", changed_binding)
    cancelled = await GoalTaskControls(runtime).apply(goal.id, "cancel")
    assert cancelled.pending_task_control == "cancel" and attempts == ["cancel"]
    assert tasks.executable(task_id)["status"] == "queued"
    await runtime.reconcile_goal_task_controls(*scope[:2])
    assert attempts == ["cancel"] and tasks.executable(task_id)["status"] == "queued"


def _make_store(tmp_path, name: str = "goals.db") -> Store:
    return Store(tmp_path / name, [])


def test_goal_models_strict_validation():
    with pytest.raises(ValidationError):
        GoalCreate(title="   ")

    with pytest.raises(ValidationError):
        GoalCreate(title="extra field", unknown_field=123)  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        GoalCheckpoint(depth=2)

    with pytest.raises(ValidationError):
        GoalCreate(title="bad depth", metadata={"depth": 2})

    with pytest.raises(ValidationError):
        GoalCreate(title="bad backoff", backoff_base_seconds=60.0, backoff_max_seconds=10.0)


def test_goal_creation_scoping_and_dedup(tmp_path):
    store = _make_store(tmp_path)
    try:
        runner = AlwaysOnGoalRunner(store, clock=lambda: 1000.0)
        g1 = runner.create_goal(
            {
                "account_id": "acc_1",
                "character_id": "char_a",
                "scope": "owner",
                "domain": "research",
                "title": "追踪开源项目发布",
                "trigger": "manual",
                "dedup_key": "watch-repo-1",
            }
        )
        g1_dup = runner.create_goal(
            {
                "account_id": "acc_1",
                "character_id": "char_a",
                "scope": "owner",
                "domain": "research",
                "title": "追踪开源项目发布（重复）",
                "trigger": "manual",
                "dedup_key": "watch-repo-1",
            }
        )
        assert g1_dup.id == g1.id

        g_other_acc = runner.create_goal(
            {
                "account_id": "acc_2",
                "character_id": "char_a",
                "scope": "owner",
                "domain": "research",
                "title": "另一个账号的目标",
                "trigger": "manual",
                "dedup_key": "watch-repo-1",
            }
        )
        assert g_other_acc.id != g1.id

        assert runner.get_goal(g1.id, account_id="acc_1", character_id="char_a") is not None
        assert runner.get_goal(g1.id, account_id="acc_2", character_id="char_a") is None
        assert len(runner.list_goals(account_id="acc_1", character_id="char_a")) == 1

        runner.cancel_goal(g1.id, account_id="acc_1")
        g1_new = runner.create_goal(
            {
                "account_id": "acc_1",
                "character_id": "char_a",
                "scope": "owner",
                "domain": "research",
                "title": "取消后重新创建",
                "trigger": "manual",
                "dedup_key": "watch-repo-1",
            }
        )
        assert g1_new.id != g1.id
    finally:
        store.close()


async def test_schedule_trigger_and_recurring_execution(tmp_path):
    store = _make_store(tmp_path)
    now = [1000.0]
    emitted: list[tuple[str, dict]] = []
    runs: list[int] = []

    async def executor(goal, checkpoint):
        runs.append(checkpoint.step_index)
        return {
            "status": "continue",
            "cursor": f"cycle-{checkpoint.step_index + 1}",
            "state_patch": {"last_run": now[0]},
            "summary": f"完成第 {checkpoint.step_index + 1} 轮巡检",
        }

    try:
        runner = AlwaysOnGoalRunner(
            store,
            task_executor=executor,
            event_sink=lambda evt_type, payload: emitted.append((evt_type, payload)),
            clock=lambda: now[0],
        )
        goal = runner.create_goal(
            GoalCreate(
                account_id="100",
                character_id="aqua",
                domain="bilibili",
                title="定时巡检评论区趋势",
                trigger="schedule",
                trigger_config={"interval_seconds": 60, "start_immediately": False, "recurring": True},
            )
        )
        assert goal.next_run_at == 1060.0

        # Before due time -> nothing executes.
        assert await runner.step_due_goals(now=1030.0) == []
        assert runs == []

        # At due time -> runs step 0 and schedules step 1 at +60s.
        now[0] = 1060.0
        res1 = await runner.step_due_goals(now=now[0])
        assert len(res1) == 1
        assert res1[0]["status"] == "active"
        refreshed = runner.get_goal(goal.id)
        assert refreshed is not None
        assert refreshed.checkpoint.step_index == 1
        assert refreshed.checkpoint.cursor == "cycle-1"
        assert refreshed.next_run_at == 1120.0

        # SSE-compatible progress event emitted.
        assert any(
            evt_type == "tool_activity"
            and payload.get("tool") == "always_on_goal"
            and payload.get("data", {}).get("event_type") == "goal_progress"
            for evt_type, payload in emitted
        )

        # Next interval -> runs step 1.
        now[0] = 1120.0
        await runner.step_due_goals(now=now[0])
        assert runs == [0, 1]
    finally:
        store.close()


async def test_event_and_state_change_triggers(tmp_path):
    store = _make_store(tmp_path)
    now = [2000.0]
    seen_events: list[dict] = []

    async def executor(goal, checkpoint):
        seen_events.append(dict(checkpoint.state))
        return {"status": "completed", "summary": "已响应触发事件"}

    try:
        runner = AlwaysOnGoalRunner(store, task_executor=executor, clock=lambda: now[0])
        ev_goal = runner.create_goal(
            GoalCreate(
                account_id="100",
                character_id="aqua",
                domain="bilibili",
                title="收到合作私信时提醒并整理",
                trigger="event",
                trigger_config={"event_kind": "dm_received"},
            )
        )
        sc_goal = runner.create_goal(
            GoalCreate(
                account_id="100",
                character_id="aqua",
                domain="game",
                title="直播开播状态变化时准备开场笔记",
                trigger="state_change",
                trigger_config={"state_key": "live_status", "expected_value": "streaming"},
            )
        )

        # Neither event nor state_change goal is due initially.
        assert await runner.step_due_goals(now=now[0]) == []

        # Unrelated event / non-matching state are ignored.
        assert runner.trigger_event("other_event", payload={"x": 1}, now=now[0]) == []
        assert runner.notify_state_change("live_status", "offline", now=now[0]) == []
        assert await runner.step_due_goals(now=now[0]) == []

        # Matching event triggers ev_goal only.
        triggered_ev = runner.trigger_event("dm_received", payload={"sender": "200"}, now=now[0])
        assert [g.id for g in triggered_ev] == [ev_goal.id]

        # Matching state_change triggers sc_goal.
        triggered_sc = runner.notify_state_change("live_status", "streaming", now=now[0])
        assert [g.id for g in triggered_sc] == [sc_goal.id]
        # Duplicate identical state change does not re-trigger.
        assert runner.notify_state_change("live_status", "streaming", now=now[0]) == []

        outcomes = await runner.step_due_goals(now=now[0])
        assert len(outcomes) == 2
        assert all(item["status"] == "completed" for item in outcomes)
        assert any(s.get("last_event", {}).get("payload", {}).get("sender") == "200" for s in seen_events)
        assert any(s.get("last_observed_value") == "streaming" for s in seen_events)
    finally:
        store.close()


async def test_checkpoint_persistence_across_reinstantiation(tmp_path):
    db_path = tmp_path / "persisted_goals.db"
    now = [3000.0]

    async def step_one_executor(goal, checkpoint):
        assert checkpoint.step_index == 0
        return {
            "status": "continue",
            "cursor": "page-2",
            "state_patch": {"items": ["alpha", "beta"]},
            "summary": "已保存第 1 阶段检查点",
        }

    store1 = Store(db_path, [])
    try:
        runner1 = AlwaysOnGoalRunner(store1, task_executor=step_one_executor, clock=lambda: now[0])
        goal = runner1.create_goal(
            GoalCreate(
                account_id="100",
                character_id="aqua",
                domain="research",
                title="跨重启多阶段调研",
                trigger="manual",
            )
        )
        res1 = await runner1.step_due_goals(now=now[0])
        assert res1 == [{"goal_id": goal.id, "status": "active", "step_id": f"{goal.id}:step:0:0"}]
    finally:
        store1.close()

    # Re-instantiate Store, AlwaysOnGoalStore, and AlwaysOnGoalRunner from disk.
    observed_checkpoints: list[GoalCheckpoint] = []

    async def step_two_executor(goal, checkpoint):
        observed_checkpoints.append(checkpoint)
        assert checkpoint.step_index == 1
        assert checkpoint.cursor == "page-2"
        assert checkpoint.state["items"] == ["alpha", "beta"]
        return {
            "status": "completed",
            "state_patch": {"items": [*checkpoint.state["items"], "gamma"]},
            "output": {"count": 3},
            "summary": "恢复检查点并完成调研",
        }

    store2 = Store(db_path, [])
    try:
        goal_store2 = AlwaysOnGoalStore(store2)
        runner2 = AlwaysOnGoalRunner(goal_store2, task_executor=step_two_executor, clock=lambda: now[0] + 10.0)
        res2 = await runner2.step_due_goals(now=now[0] + 10.0)
        assert len(res2) == 1
        assert res2[0]["status"] == "completed"

        final_goal = runner2.get_goal(goal.id)
        assert final_goal is not None
        assert final_goal.status == "completed"
        assert final_goal.checkpoint.step_index == 2
        assert final_goal.checkpoint.state["items"] == ["alpha", "beta", "gamma"]
        assert len(runner2.list_steps(goal.id)) == 2
        assert len(observed_checkpoints) == 1
    finally:
        store2.close()


async def test_depth_limit_blocks_nested_execution_and_allows_flat_dispatch(tmp_path):
    store = _make_store(tmp_path)
    tasks = TaskRuntime(store, TaskIdentity(store, lambda: "aqua", lambda: ["100", "aqua", 1, None]), None)
    dispatched_task_ids: list[str] = []

    try:
        # 1. Calling step_due_goals while inside ACTIVE_TASK_EXECUTION is blocked.
        runner = AlwaysOnGoalRunner(store, task_executor=lambda g, c: {"status": "completed"}, clock=lambda: 4000.0)
        token = ACTIVE_TASK_EXECUTION.set("task-existing")
        try:
            with pytest.raises(GoalDepthError):
                await runner.step_due_goals(now=4000.0)
        finally:
            ACTIVE_TASK_EXECUTION.reset(token)

        # 2. Recursive call to step_due_goals from inside an executor hits GoalDepthError and fails the step cleanly.
        async def recursive_executor(goal, checkpoint):
            await runner.step_due_goals(now=4001.0)
            return {"status": "completed"}

        runner_rec = AlwaysOnGoalRunner(store, task_executor=recursive_executor, clock=lambda: 4000.0)
        g_rec = runner_rec.create_goal(GoalCreate(title="试图嵌套调度", max_retries=0))
        rec_out = await runner_rec.step_due_goals(now=4000.0)
        assert rec_out[0]["status"] == "failed"
        assert "深度限制为 1" in (runner_rec.get_goal(g_rec.id).last_error or "")

        # 3. Depth 0 -> TaskRuntime.create() (depth 1) succeeds cleanly.
        async def flat_task_executor(goal, checkpoint):
            created = tasks.create("11111111-1111-4111-8111-111111111111", f"执行目标: {goal.title}")
            dispatched_task_ids.append(created["id"])
            return {"status": "completed", "output": {"task_id": created["id"]}}

        runner_ok = AlwaysOnGoalRunner(store, task_executor=flat_task_executor, clock=lambda: 4000.0)
        g_ok = runner_ok.create_goal(GoalCreate(title="单层派发给 TaskRuntime"))
        ok_out = await runner_ok.step_due_goals(now=4000.0)
        assert ok_out[0]["goal_id"] == g_ok.id
        assert ok_out[0]["status"] == "completed"
        assert len(dispatched_task_ids) == 1
    finally:
        store.close()


async def test_approval_gating_waiting_approve_resume_completed_and_rejection(tmp_path):
    store = _make_store(tmp_path)
    now = [5000.0]
    executions: list[dict | None] = []

    async def publish_executor(goal, checkpoint, approval=None):
        executions.append(approval)
        return {
            "status": "completed",
            "action": "publish_dynamic",
            "risk_tier": "T2",
            "output": {"dynamic_id": "998877"},
            "summary": "已凭审批回执发布动态",
        }

    try:
        runner = AlwaysOnGoalRunner(store, task_executor=publish_executor, clock=lambda: now[0])

        # Case A: Pre-execution T2 gate prevents executor from running before approval.
        g_pub = runner.create_goal(
            GoalCreate(
                account_id="100",
                character_id="aqua",
                domain="creative",
                title="发布周报动态",
                risk_tier="T2",
                requires_approval=True,
                metadata={"action": "publish_dynamic", "target": "bilibili_dynamic"},
            )
        )
        out1 = await runner.step_due_goals(now=now[0])
        assert out1[0]["status"] == "waiting_approval"
        assert out1[0]["gated"] is True
        assert executions == []

        # Cannot bypass waiting_approval via resume_goal directly or via pause -> resume.
        with pytest.raises(ValueError, match="approve_goal_step"):
            runner.resume_goal(g_pub.id)
        runner.pause_goal(g_pub.id, reason="先暂停一下")
        restored = runner.resume_goal(g_pub.id)
        assert restored.status == "waiting_approval"
        assert executions == []

        # Approve step without immediate resume, then explicitly resume_goal -> step_due_goals -> completed.
        approved_paused = runner.approve_goal_step(g_pub.id, approved_by="owner-1", resume=False, now=now[0] + 5)
        assert approved_paused.status == "paused"
        assert len(approved_paused.checkpoint.approved_receipts) == 1

        resumed = runner.resume_goal(g_pub.id, now=now[0] + 6)
        assert resumed.status == "active"

        out2 = await runner.step_due_goals(now=now[0] + 6)
        assert out2[0]["status"] == "completed"
        assert len(executions) == 1
        assert executions[0] is not None
        assert executions[0]["decision"] == "approved"
        assert executions[0]["approved_by"] == "owner-1"

        # Case B: Mid-execution T0 -> waiting_approval -> approve -> completed, plus rejection.
        async def two_phase_executor(goal, checkpoint, approval=None):
            if approval is None:
                return {
                    "status": "waiting_approval",
                    "action": "send_dm",
                    "risk_tier": "T2",
                    "state_patch": {"draft": "你好！"},
                    "approval_payload": {"summary": "向合作方发送私信", "expires_at": now[0] + 60},
                }
            return {"status": "completed", "action": "send_dm", "risk_tier": "T2", "output": {"sent": True}}

        runner2 = AlwaysOnGoalRunner(store, task_executor=two_phase_executor, clock=lambda: now[0])
        g_dm = runner2.create_goal(GoalCreate(title="起草并发送合作私信", domain="bilibili"))
        await runner2.step_due_goals(now=now[0])
        waiting = runner2.get_goal(g_dm.id)
        assert waiting is not None and waiting.status == "waiting_approval"

        # Expired approval is rejected cleanly.
        with pytest.raises(ValueError, match="过期"):
            runner2.approve_goal_step(g_dm.id, now=now[0] + 120)

        # Explicit rejection pauses goal and records rejected step.
        rejected = runner2.approve_goal_step(g_dm.id, approved=False, decision_note="暂不发送", now=now[0] + 10)
        assert rejected.status == "paused"
        assert rejected.approval_payload is None
        assert any(step.status == "rejected" for step in runner2.list_steps(g_dm.id))
    finally:
        store.close()


async def test_failure_backoff_and_exhaustion_pause_or_fail(tmp_path):
    store = _make_store(tmp_path)
    now = [6000.0]

    async def failing_executor(goal, checkpoint):
        if checkpoint.attempts == 0:
            raise RuntimeError("upstream timeout with SESSDATA=secret123")
        if checkpoint.attempts == 1:
            await asyncio.sleep(0.5)
        return {"status": "failed", "error": "still broken"}

    try:
        runner = AlwaysOnGoalRunner(
            store,
            task_executor=failing_executor,
            clock=lambda: now[0],
            step_timeout_seconds=0.1,
        )
        g_fail = runner.create_goal(
            GoalCreate(
                title="重试退避测试",
                max_retries=2,
                backoff_base_seconds=10.0,
                backoff_max_seconds=60.0,
            )
        )
        g_pause = runner.create_goal(
            GoalCreate(
                title="耗尽后自动暂停",
                max_retries=0,
                trigger_config={"pause_on_failure": True},
            )
        )

        # Tick 1 at t=6000: g_fail fails attempt 1 -> backoff +10s (6010); g_pause exhausts -> paused.
        await runner.step_due_goals(now=now[0])
        g_fail_after_1 = runner.get_goal(g_fail.id)
        assert g_fail_after_1 is not None
        assert g_fail_after_1.status == "active"
        assert g_fail_after_1.next_run_at == 6010.0
        assert "SESSDATA" not in (g_fail_after_1.last_error or "")

        g_pause_after = runner.get_goal(g_pause.id)
        assert g_pause_after is not None
        assert g_pause_after.status == "paused"

        # Before backoff deadline -> skipped.
        assert await runner.step_due_goals(now=6005.0) == []

        # Tick 2 at t=6010: times out -> backoff +20s (6030).
        now[0] = 6010.0
        await runner.step_due_goals(now=now[0])
        g_fail_after_2 = runner.get_goal(g_fail.id)
        assert g_fail_after_2 is not None
        assert g_fail_after_2.status == "active"
        assert g_fail_after_2.next_run_at == 6030.0

        # Tick 3 at t=6030: exceeds max_retries=2 -> transitions to failed.
        now[0] = 6030.0
        await runner.step_due_goals(now=now[0])
        g_fail_after_3 = runner.get_goal(g_fail.id)
        assert g_fail_after_3 is not None
        assert g_fail_after_3.status == "failed"
        assert g_fail_after_3.next_run_at is None

        # Manual resume_goal recovers failed goal cleanly.
        recovered = runner.resume_goal(g_fail.id, now=6040.0)
        assert recovered.status == "active"
        assert recovered.checkpoint.consecutive_failures == 0
        assert recovered.last_error is None
    finally:
        store.close()


async def test_active_summary_for_activity_bounded_and_safe(tmp_path):
    store = _make_store(tmp_path)
    now = [7000.0]

    async def wait_executor(goal, checkpoint):
        return {
            "status": "waiting_approval",
            "action": "publish_video",
            "risk_tier": "T2",
            "approval_payload": {
                "summary": "发布视频到 https://example.com/secret?token=sk-secret12345678",
            },
        }

    try:
        runner = AlwaysOnGoalRunner(store, task_executor=wait_executor, clock=lambda: now[0])
        owner_active = runner.create_goal(
            GoalCreate(
                account_id="100",
                character_id="aqua",
                scope="owner",
                domain="research",
                title="Owner 长期调研" + "x" * 160,
                priority=80,
                checkpoint=GoalCheckpoint(cursor="page-1", state={"private_secret": "do-not-expose"}),
                metadata={"internal": "hidden"},
            )
        )
        owner_wait = runner.create_goal(
            GoalCreate(
                account_id="100",
                character_id="aqua",
                scope="owner",
                domain="creative",
                title="等待审批的视频发布",
                priority=99,
            )
        )
        # Public goal must NEVER mix into owner activity summary, and vice versa.
        runner.create_goal(
            GoalCreate(
                account_id="100",
                character_id="aqua",
                scope="public",
                domain="general",
                title="Public 外部展示目标",
                priority=95,
            )
        )
        # Completed goal should not appear in active summary.
        done_goal = runner.create_goal(GoalCreate(account_id="100", character_id="aqua", title="已完成目标"))
        runner.store.patch_goal(done_goal.id, {"status": "completed", "clear_next_run_at": True})

        # Step owner_wait (priority 90) so it becomes waiting_approval, while pausing owner_active first or limiting to 1.
        await runner.step_due_goals(now=now[0], limit=1)
        runner.store.patch_goal(
            owner_active.id,
            {"last_error": "Traceback (most recent call last)\nSESSDATA=abc123\n网络请求暂时超时"},
        )

        summary = runner.active_summary_for_activity(account_id="100", character_id="aqua", scope="owner", limit=5)
        ids = {item["id"] for item in summary}
        assert ids == {owner_wait.id, owner_active.id}

        wait_proj = next(item for item in summary if item["id"] == owner_wait.id)
        assert wait_proj["needs_approval"] is True
        assert "https://" not in (wait_proj["approval_summary"] or "")
        assert "sk-secret12345678" not in (wait_proj["approval_summary"] or "")

        active_proj = next(item for item in summary if item["id"] == owner_active.id)
        assert len(active_proj["title"]) <= 120
        assert "private_secret" not in active_proj
        assert "metadata" not in active_proj
        assert "SESSDATA" not in (active_proj["last_error"] or "")
        assert "Traceback" not in (active_proj["last_error"] or "")
    finally:
        store.close()
