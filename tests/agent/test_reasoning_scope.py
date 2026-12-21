"""Foreground turns and delegated work can overlap and spawn additional tasks."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tuber_studio.agent.chat.models import ChatTurn
from tuber_studio.agent.chat.transport import ChatTransport
from tuber_studio.agent.tasks.runtime import TaskRuntime
from tuber_studio.agent.tasks.subagents import SubagentCoordinator
from tuber_studio.infra.inference.reasoning import PREFERENCE_KEY, requested_effort


async def test_overlapping_turn_and_delegation_snapshot_then_restore(store):
    store.set(PREFERENCE_KEY, {"chat_effort": "medium", "subagent_effort": "xhigh"})
    entered = asyncio.Event()
    resume = asyncio.Event()
    work = {"id": "probe", "revision": 1, "pending_control": None, "steps": [], "plan": {}}
    observed = []

    async def step(_task):
        observed.append(requested_effort())
        entered.set()
        await resume.wait()
        observed.append(requested_effort())

    worker = SimpleNamespace(store=store, _validate_reads=lambda *_: None, _step=step, _finish_control=step)
    worker.subagents = SubagentCoordinator(worker)

    async def chat(*args, **kwargs):
        assert requested_effort() == "medium"
        job = asyncio.create_task(TaskRuntime._advance(worker, work))
        await asyncio.wait_for(entered.wait(), timeout=3)
        assert requested_effort() == "medium"
        store.set(PREFERENCE_KEY, {"chat_effort": "high", "subagent_effort": "low"})
        resume.set()
        await job
        await TaskRuntime._advance(worker, {**work, "pending_control": True})
        assert requested_effort() == "medium"

    ctx = SimpleNamespace(store=store, runtime=SimpleNamespace(character={}), pending={},
                          binding=lambda _: (), conversation=lambda _: "test")
    transport = SimpleNamespace(ctx=ctx, _send=chat)
    turn = ChatTurn(request_id=uuid4(), message="看看今天的任务")
    await ChatTransport.send(transport, turn)
    assert observed == ["xhigh", "xhigh", "low", "low"]
    assert not ctx.pending and requested_effort() == "high"


async def test_cancelled_delegation_releases_its_effort(store):
    store.set(PREFERENCE_KEY, {"subagent_effort": "low"})

    async def cancelled(_task):
        assert requested_effort() == "low"
        raise asyncio.CancelledError

    worker = SimpleNamespace(store=store, _finish_control=cancelled)
    worker.subagents = SubagentCoordinator(worker)
    with pytest.raises(asyncio.CancelledError):
        await TaskRuntime._advance(worker, {"id": "cancel", "revision": 1, "pending_control": True})
    assert requested_effort() == "high"
