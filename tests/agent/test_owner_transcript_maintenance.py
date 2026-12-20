"""Exercise durable owner projections without model, media or platform writes."""

import json
from itertools import count
from uuid import UUID

import pytest

from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.agent.chat.front_dialogue import dialogue_turns
from tuber_studio.agent.chat.maintenance import OwnerTranscript
from tuber_studio.agent.chat.models import ChatIntent
from tuber_studio.agent.heartbeat.state import run_always_on_maintenance
from tuber_studio.agent.tasks.history import history_preference
from tuber_studio.app import create_app


class Meter:
    uses_model_card = True
    capacity_window = 3600
    config = {"max_tokens": 512}
    interrupt = None

    def __init__(self):
        self.calls, self.measured = [], []

    async def count_tokens(self, messages):
        self.measured.append(messages)
        return 3000 if "较早承诺" in str(messages) else 300

    async def summarize(self, messages, *, max_tokens):
        self.calls.append(messages)
        if self.interrupt:
            self.interrupt()
        return "周五答复测试结果"


@pytest.fixture
async def owner(settings, monkeypatch):
    app = create_app(settings, adapter=ControlledPlatform())
    chat = app.state.operator_chat
    runtime = app.state.runtime
    provider = Meter()
    monkeypatch.setattr(runtime, "foreground_chat_llm", lambda: provider)
    char = runtime.character
    sequence = count(1)

    def record(text, *, voice=False):
        # The transcript's tie-breaker for identical creation times is request_id.
        request_id = str(UUID(int=next(sequence)))
        with runtime.store.db as db:
            chat.transport._record_turn(
                db, {"reply_text": "答复", "private": True, "assistant_context": True},
                request_id, text, ChatIntent(action="chat"), char, "角色", {}, "call" if voice else None,
            )
        return request_id

    async def tick():
        report, _ = await run_always_on_maintenance(
            runtime, runtime.store, char_id=char["id"], account_id=chat.context.account(),
            now=11, last_dreaming_at=11,
        )
        return report.get("context", {}).get("state")

    try:
        yield runtime, chat.context, provider, record, tick
    finally:
        await app.state.bilibili_account.adapter.close()
        runtime.store.close()


async def test_owner_idle_preemption_restart_latest_raw_and_exact_source(owner, monkeypatch):
    runtime, ctx, provider, record, tick = owner
    char = runtime.character
    scope = ctx.scope(char)
    record("通话来源不能加入", voice=True)
    assert not runtime.owner_transcript.pending(char)
    first = record("较早承诺")
    record("次日跟进")
    monkeypatch.setattr(runtime, "private_call_active", lambda: True, raising=False)
    assert not await tick() and not provider.measured
    monkeypatch.setattr(runtime, "private_call_active", lambda: False)
    provider.interrupt = lambda: record("实时新增")
    assert await tick() == "deferred"
    assert not runtime.context.existing(scope, char)["transcript_summary"]
    provider.interrupt = None
    runtime.owner_transcript = OwnerTranscript(ctx)
    assert await tick() == "compacted"
    row = runtime.context.existing(scope, char)
    summary = json.loads(row["transcript_summary"])
    assert summary["ranges"][0]["first"] == "turn:" + first
    assert "实时新增" not in str(provider.calls) and "通话来源不能加入" not in str(provider.measured)
    assert "较早承诺" in ctx.original(first)["text"]
    count = len(provider.measured)
    assert not await tick() and len(provider.measured) == count
    history = ctx.assistant_history(char, ctx.account(), full_turns=True, include_source_ids=True)
    projected = await runtime.context.prepare_transcript(
        scope, char, [{"role": "system", "content": "新模板"}], dialogue_turns(history),
        [{"role": "user", "content": "今天呢？"}], provider=provider, output_tokens=512,
    )
    assert "周五答复测试结果" in str(projected) and "较早承诺" not in str(projected)
    assert "实时新增" in str(projected) and projected[-1]["content"] == "今天呢？"
    assert len(provider.calls) == 2


async def test_owner_history_revocation_in_flight_and_session_switch(owner):
    runtime, ctx, provider, record, tick = owner
    char = runtime.character
    scope = ctx.scope(char)
    first = record("较早承诺")
    record("新消息")
    key = f"operator_conversation:{ctx.private_owner}:{char['id']}"
    runtime.store.set(key, "other")
    assert not await tick() and not provider.measured
    runtime.store.set(key, char["id"])
    provider.interrupt = lambda: history_preference(runtime, False)
    assert await tick() == "deferred"
    assert not ctx.original(first)["available"]
    assert await tick() == "unavailable"
    assert not runtime.context.existing(scope, char)["transcript_summary"]
    record("停用后")
    assert not await tick() and len(provider.calls) == 1


async def test_idle_checks_only_new_watermarks_and_preserves_evidence_after_failure(owner):
    runtime, ctx, provider, record, tick = owner
    char = runtime.character
    scope = ctx.scope(char)
    record("问天气")
    record("问下周安排")
    assert await tick() == "checked"
    assert len(provider.measured) == 1 and not provider.calls
    assert not await tick() and len(provider.measured) == 1
    first = record("较早承诺")
    record("新问题")

    def outage():
        raise TimeoutError()

    provider.interrupt = outage
    assert await tick() == "failed"
    row = runtime.context.existing(scope, char)
    assert row["last_error"] and row["maintenance"] == "failed" and not row["transcript_summary"]
    assert not await tick() and len(provider.calls) == 1
    assert "较早承诺" in ctx.original(first)["text"]
    provider.interrupt = None
    record("再次跟进")
    assert await tick() == "compacted"
    latest = runtime.context.existing(scope, char)
    assert not latest["last_error"] and latest["oldest_source_at"] == row["oldest_source_at"]
