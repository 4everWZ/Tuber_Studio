"""Synthetic token frames and SQLite conflicts. No model or platform traffic."""

import json

import pytest

from tuber_studio.core.errors import ContextWindowExceeded, IncompleteCompaction
from tuber_studio.persona.context.budget import SummaryOperation
from tuber_studio.persona.context.compaction import SUMMARY_PREFIX
from tuber_studio.persona.context.manager import ContextManager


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
