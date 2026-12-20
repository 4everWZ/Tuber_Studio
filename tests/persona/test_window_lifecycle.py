"""Synthetic token frames and SQLite conflicts. No model or platform traffic."""

import json

import pytest

from tuber_studio.core.errors import ContextWindowExceeded, IncompleteCompaction
from tuber_studio.persona.context.budget import SummaryOperation
from tuber_studio.persona.context.compaction import SUMMARY_PREFIX
from tuber_studio.persona.context.maintenance import maintain_window
from tuber_studio.persona.context.manager import ContextManager
from tuber_studio.persona.context.sources import read_turn


class Meter:
    capacity_window = 1000
    config = {"context_tokens": 1000, "context_source": "model_card", "compaction_max_tokens": 80}

    def __init__(self):
        self.calls = []
        self.summary_size = 80

    async def count_tokens(self, items):
        if items[0]["content"] == "摘要前缀":
            return 120
        if items[0]["content"].startswith("B"):
            return int(items[0]["content"][1:]) + sum(
                len(item["content"].removeprefix(SUMMARY_PREFIX + "\n")) for item in items[1:]
            )
        return 200

    async def summarize(self, messages, *, max_tokens):
        self.calls.append(messages)
        return "摘" * self.summary_size


def turn(size):
    return [{"role": "user", "content": "甲" * size}]


async def project(manager, base=100, turns=None, **kwargs):
    return await manager.prepare_transcript(
        "test", manager.store.character(), [{"role": "system", "content": f"B{base}"}],
        turns or [turn(720)], output_tokens=100, **kwargs,
    )


async def test_cached_summary_remeasured_even_below_trigger_and_new_raw_turns_exempt(settings, store):
    provider = Meter()
    manager = ContextManager(settings, store, provider)
    await project(manager)
    assert len(provider.calls) == 1
    restored = ContextManager(settings, store, provider)
    messages = await project(restored, turns=[turn(720), turn(400)])
    assert len(provider.calls) == 1 and messages[-1] == turn(400)[0]
    provider.summary_size = 76
    messages = await project(restored, base=710)
    assert len(provider.calls) == 2
    assert messages[-1]["content"].endswith("摘" * 76) and await provider.count_tokens(messages) == 786


async def test_overbudget_replacement_keeps_previous_install(settings, store):
    manager = ContextManager(settings, store, Meter())
    await project(manager)
    before = manager.existing("test", store.character())
    with pytest.raises(ContextWindowExceeded, match="40%"):
        await project(manager, base=710)
    assert manager.existing("test", store.character())["transcript_summary"] == before["transcript_summary"]


@pytest.mark.parametrize("transcript", [True, False])
async def test_equal_timestamp_conflict_does_not_return_or_install_stale_projection(settings, store, transcript):
    class Changed(Meter):
        async def summarize(self, messages, *, max_tokens):
            store.execute("UPDATE context_windows SET history='[]',updated_at=updated_at WHERE mode='test'")
            return "旧候选"

    manager = ContextManager(settings, store, Changed())
    character = store.character()
    manager.record_source("test", character, {"event_id": "a", "text": "原话"})
    with pytest.raises(IncompleteCompaction, match="修订"):
        if transcript:
            await project(manager)
        else:
            await manager._compact(manager.existing("test", character), turn(10), [], output_tokens=100)
    row = manager.existing("test", character)
    assert row["transcript_summary"] is None and row["history"] == "[]" and row["compact_count"] == 0


def test_rebuild_rejects_deleted_then_recreated_empty_target(settings, store):
    manager = ContextManager(settings, store, Meter())
    character = store.character()
    manager.window("test", character)
    staged = manager.source_candidate("test", character, [{"event_id": "1", "text": "原话"}])
    try:
        store.execute("DELETE FROM context_windows WHERE mode='test'")
        manager.window("test", character)
        with pytest.raises(IncompleteCompaction):
            manager.install_candidate("test", character, staged)
        assert not json.loads(manager.existing("test", character)["history"])
    finally:
        staged.store.close()


async def test_summary_operation_refuses_individual_and_aggregate_overrun():
    provider = Meter()
    operation = SummaryOperation(provider, 300, {"compaction_max_retries": 0})
    with pytest.raises(ContextWindowExceeded):
        await operation.request(turn(10), 101)
    for _ in range(4):
        await operation.request(turn(10), 100)
    with pytest.raises(IncompleteCompaction, match="累计"):
        await operation.request(turn(10), 1)
    assert len(provider.calls) == 4


async def test_last_instruction_counts_even_when_no_history_can_be_removed(settings, store):
    provider = Meter()
    manager = ContextManager(settings, store, provider)
    seen = []

    def finalize(messages):
        messages.append({"role": "system", "content": "最后的要求"})
        return messages

    async def count(messages):
        seen.append(messages)
        return 901 if messages[-1]["content"] == "最后的要求" else 100

    with pytest.raises(ContextWindowExceeded):
        await manager.prepare("test", store.character(), {"event_id": "new", "text": "当前问题"},
                              output_tokens=100, count_tokens=count, finalize=finalize)
    assert len(seen) == 1 and not provider.calls


async def test_replayed_sources_stay_omitted_across_reloads_and_exact_reads_check_revisions(settings, store):
    provider = Meter()
    manager = ContextManager(settings, store, provider)
    first = [{"role": "user", "content": "原文" * 370, "_source_id": "source:a"}]
    second = [{"role": "user", "content": "新问题", "_source_id": "source:b"}]
    turns = [first, first, second]
    await project(manager, turns=turns)
    await project(ContextManager(settings, store, provider), turns=turns)
    assert len(provider.calls) == 1 and str(provider.calls).count("source:a") == 1
    assert manager.status()["projection_budget"]["omitted"] == 1
    page = read_turn(turns, "source:a", validate=lambda: None, size=100)
    assert page["next"] == "source:b" and page["next_offset"] == 100
    continuation = dict(offset=page["next_offset"], revision=page["revision"], validate=lambda: None)
    assert read_turn(turns, "source:a", **continuation)["available"]
    assert not read_turn([second], "source:a", **continuation)["available"]
    first[0]["content"] = "更正"
    assert not read_turn(turns, "source:a", **continuation)["available"]


async def test_idle_rechecks_after_foreground_arrival_and_restart(settings, store):
    scope = 'comments:["a","sample","resource","thread"]'
    char = store.character()

    class Busy(Meter):
        config = Meter.config | {"operations_max_tokens": 100}
        interrupted = False

        async def count_tokens(self, items):
            if "原问题" in str(items) and not any("摘要" in str(item["content"]) for item in items):
                return 830
            return 200

        async def summarize(self, messages, *, max_tokens):
            if not self.interrupted:
                self.interrupted = True
                manager.record_source(scope, char, {"event_id": "new", "text": "前台新增"}, "comment_draft")
            return await super().summarize(messages, max_tokens=max_tokens)

    provider = Busy()
    manager = ContextManager(settings, store, provider)
    manager.record_source(scope, char, {"event_id": "first", "text": "原问题"}, "comment_draft")
    assert not manager.next_dirty_window(char, "b")
    result = await maintain_window(manager, char, "a", current=lambda: True)
    assert result["state"] == "conflict"
    assert "前台新增" in manager.existing(scope, char)["history"]
    manager = ContextManager(settings, store, provider)
    result = await maintain_window(manager, char, "a", current=lambda: True)
    assert result["state"] == "compacted"
    assert (await maintain_window(manager, char, "a", current=lambda: True))["state"] == "idle"
    assert len(provider.calls) == 2


async def test_heartbeat_only_admits_dirty_current_windows_outside_call(runtime, monkeypatch):
    from tuber_studio.agent.heartbeat.state import run_always_on_maintenance

    class Provider(Meter):
        uses_model_card = True
        server_tokens = 1000
        config = Meter.config | {"operations_max_tokens": 100}
        measurements = 0

        async def ensure_capacity(self):
            pass

        async def count_tokens(self, items):
            self.measurements += 1
            return 200

    scope = 'comments:["a","sample","resource","thread"]'
    provider = Provider()
    manager = runtime.operation_context
    manager.provider = provider
    manager.record_source(scope, runtime.character, {"event_id": "one", "text": "问题"}, "comment_draft")
    manager.record_source(scope, runtime.character, {"event_id": "two", "text": "补充"}, "comment_draft")
    active = True
    monkeypatch.setattr(runtime, "private_call_active", lambda: active, raising=False)
    monkeypatch.setattr(runtime, "account", type("Account", (), {"context_account_id": lambda self: "a"})(),
                        raising=False)

    async def tick():
        await run_always_on_maintenance(runtime, runtime.store, char_id=runtime.character["id"],
                                        account_id="a", now=1, last_dreaming_at=1)

    await tick()
    assert not provider.measurements
    active = False
    await tick()
    await tick()
    assert provider.measurements == 1 and not provider.calls
    assert manager.status(scope, runtime.character)["maintenance"] == "checked"
