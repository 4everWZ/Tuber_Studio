"""Offline generation drift, independent receipt proof and exact cold-source reads."""

import json
import sqlite3

import pytest

from tests.support.operations_helpers import comments as comments
from tuber_studio.agent.chat.front_dialogue import _thin_system_messages, dialogue_turns
from tuber_studio.core.errors import ContextWindowExceeded, IncompleteCompaction
from tuber_studio.core.store import StoreConnection, dump
from tuber_studio.operations.kernel.event_archive import EventArchive, event_row, recent_event_rows
from tuber_studio.persona.context.compaction import SUMMARY_PREFIX
from tuber_studio.persona.context.manager import ContextManager
from tuber_studio.persona.context.sources import read_turn


class Drift:
    """An untrustworthy summarizer. Its assertions cannot authorize a source."""

    capacity_window = 12000
    server_tokens = 12000
    config = {"compaction_max_tokens": 256, "context_tokens": capacity_window, "context_source": "model_card"}
    interrupt = None

    def __init__(self):
        self.inputs = []

    async def count_tokens(self, messages):
        return len(dump(messages))

    async def summarize(self, messages, *, max_tokens):
        self.inputs.append(messages)
        if self.interrupt:
            self.interrupt()
        return "漂移陈述：平台已经确认送达，地点是真实经历。"


def test_authorized_memory_basis_stays_attached_to_the_right_statement(store):
    memory = [{"content": "周五见面", "basis": "曾经的提议，未确认"}, {"content": "称呼小舟"}]
    messages = _thin_system_messages(store.character(), "", "", unified_memories=memory, include_directive=False)
    assert messages[-1]["content"].endswith("- 周五见面（曾经的提议，未确认）\n- 称呼小舟")


def source(index, kind="dialogue", text="背景"):
    return [
        {"role": "user", "content": "  " + text + "。补充材料" * 160 + "  ",
         "_source_id": f"event:{index}", "_source_kind": kind},
        {"role": "assistant", "content": "我周四核对" if not index else "收到"},
    ]


async def project(manager, char, raw, *, base=9710, validate=None):
    return await manager.prepare_transcript(
        "durable", char, [{"role": "system", "content": "甲" * base}],
        dialogue_turns([item for turn in raw for item in turn]), [{"role": "user", "content": "当前问题"}],
        output_tokens=512, validate=validate,
    )


@pytest.mark.parametrize("generations", [3, 5, 10])
async def test_generations_reanchor_to_authorized_originals_not_prior_claims(settings, store, generations):
    provider, char, raw = Drift(), store.character(), []
    scenarios = [("commitment", "你答应周四核对"), ("correction", "更正为周五"),
                 ("fictional_life", "幻想城堡是虚构日常"), ("hypothesis", "这只是推测"), ("joke", "这是玩笑")]
    for index in range(generations):
        manager = ContextManager(settings, store, provider)
        raw.append(source(index, *(scenarios[index] if index < len(scenarios) else ())))
        frame = await project(manager, char, [raw[0], *raw])
        assert frame[1]["content"].startswith(SUMMARY_PREFIX) and frame[-1]["content"] == "当前问题"
        assert "_source" not in str(frame)
        state = manager.existing("durable", char)
        summary, budget = json.loads(state["transcript_summary"]), json.loads(state["projection_budget"])
        assert summary["generation"] == index + 1 and summary["authority"] == "derived"
        assert budget["history_tokens"] <= (budget["window"] - budget["base"] - budget["reserve"]) * 40 // 100
        assert budget["omitted"] == 1 and len(provider.inputs) == index + 1
        if index:
            assert summary["refreshed_from_originals"] == index + 1
        request = dump(provider.inputs[-1])
        assert "漂移陈述" not in request and request.count("event:0") == 1
        assert "我周四核对" in request and (not index or "更正为周五" in request)
        for kind, _ in scenarios[:index + 1]:
            assert kind in {ref["source_kind"] for ref in summary["ranges"]}
    first = summary["ranges"][0]
    offset, pieces = 0, []
    while offset is not None:
        page = read_turn(raw, first["first"], revision=first["first_revision"], validate=lambda: None,
                         offset=offset, size=120)
        assert page["position"] == 0 and page["source_kind"] == "commitment"
        assert page["end"] - page["offset"] == len(page["text"])
        pieces.append(page["text"])
        offset = page["next_offset"]
    assert json.loads("".join(pieces)) == raw[0]
    assert not store.one("SELECT 1 FROM grounded_memory WHERE scope='durable'")
    changed = [source(0, "correction", "约定已取消"), *raw[1:]]
    assert not read_turn(changed, first["first"], revision=first["first_revision"], validate=lambda: None)["available"]
    await project(manager, char, changed)
    assert "约定已取消" in str(provider.inputs[-1]) and "你答应周四核对" not in str(provider.inputs[-1])


async def test_later_generation_budget_and_concurrent_edit_do_not_install_stale_summary(settings, store):
    provider, char = Drift(), store.character()
    manager = ContextManager(settings, store, provider)
    turns = []
    for index in range(3):
        turns.append(source(index))
        await project(manager, char, turns)
    old = manager.existing("durable", char)["transcript_summary"]
    with pytest.raises(ContextWindowExceeded):
        await project(manager, char, turns, base=11380)
    assert manager.existing("durable", char)["transcript_summary"] == old
    provider.interrupt = lambda: store.execute("UPDATE context_windows SET updated_at=updated_at WHERE mode='durable'")
    with pytest.raises(IncompleteCompaction, match="修订"):
        await project(manager, char, [*turns, source(3)])
    assert manager.existing("durable", char)["transcript_summary"] == old


async def test_long_prefix_replays_marked_corrections_beside_the_increment(settings, store):
    provider, char = Drift(), store.character()
    manager = ContextManager(settings, store, provider)
    turns = [source(0, "commitment", "周四交稿"), source(1, "correction", "改为周五")]
    for generation in range(5):
        turns.extend(source(i) for i in range(len(turns), (generation + 1) * 4))
        await project(manager, char, turns)
    last = provider.inputs[-1]
    payload = json.loads(last[-1]["content"])
    assert [turn[0]["_source_id"] for turn in payload["复核原件"]] == ["event:0", "event:1"]
    assert "周四交稿" in str(payload) and "改为周五" in str(payload) and "event:19" in str(payload["新增"])
    assert len(dump(last)) + provider.config["compaction_max_tokens"] <= provider.capacity_window
    assert len(provider.inputs) == 5


async def test_every_assistant_event_needs_its_own_real_receipt_after_repeated_compaction(comments):
    provider, store = Drift(), comments.store
    char, ids = comments.runtime.character, []
    scope = comments.account_context_scope("import-local", "root", account_id="100")
    for index in range(3):
        comment_id = str(10 + index)
        comments.import_items("import-local", [{"comment_id": comment_id, "thread_id": "root",
                                              "platform_user_id": "visitor", "content": "请问进度"}])
        row = store.one("SELECT * FROM comments WHERE comment_id=?", (comment_id,))
        text = f"仅说明进展 {index}"
        draft_id = store.execute(
            "INSERT INTO drafts(comment_id,text,status,character_id,character_version,account_id,receipt) "
            "VALUES(?,?,'published',?,?,'100',?)",
            (row["id"], text, char["id"], char["version"], dump({"rpid": str(901 + index)})),
        ).lastrowid
        event = comments._comment_event(row) | {"account_id": "100"}
        comments.runtime.operation_context.record(scope, char, event, text, "comment_draft")
        ids.append((event["event_id"], draft_id))
        manager = ContextManager(comments.settings, store, provider)
        await manager.compact(scope, char, "comment_draft")
        summary = manager.history_for_model(scope, char)[-1]
        assert summary["authority"] == "derived" and summary["generation"] == index + 1
        proofs = summary["delivery_provenance"]["sources"]
        assert {item["event_id"] for item in proofs} == {event_id for event_id, _ in ids}
        assert len(summary["originals"]) == 2 * len(ids)
        assert not store.one("SELECT 1 FROM grounded_memory WHERE text LIKE '%漂移陈述%'")
    missing = summary | {"delivery_provenance": summary["delivery_provenance"] | {"sources": proofs[1:]}}
    assert not manager.history_for_model(scope, char, [missing])
    store.execute("UPDATE drafts SET status='publish_uncertain' WHERE id=?", (ids[0][1],))
    assert not any(item.get("kind") == "summary" for item in manager.history_for_model(scope, char))


async def test_cold_source_lookup_after_database_reopen_requires_id_scope_revision_and_grant(settings):
    path = settings.runtime / "cold.sqlite3"
    store = StoreConnection(sqlite3.connect(path))
    char = {"id": "whale", "version": 1}
    store.execute("CREATE TABLE browsing_events(id TEXT PRIMARY KEY,account_id TEXT,kind TEXT,source_key TEXT,"
                  "timestamp REAL,status TEXT,payload TEXT,error TEXT,created_at REAL)")
    EventArchive().setup(store.db)
    with store.db:
        for identity, timestamp in (("old", 10), ("new", 200)):
            payload = {"event_id": identity, "character_id": char["id"], "source_text": "周五再核对。" * 130,
                       "items": [{"content": "原帖"}]}
            store.db.execute("INSERT INTO browsing_events VALUES(?,'100','comment_visit','source',?,'archived',?,NULL,?)",
                             (identity, timestamp, dump(payload), timestamp))

    def originals():
        entry = event_row(store, "100", char["id"], "old")
        return [[{"role": "user", "_source_id": entry["id"], "content": json.loads(entry["payload"])["source_text"]}]]

    try:
        provider = Drift()
        manager = ContextManager(settings, store, provider)
        await project(manager, char, originals())
        ref = json.loads(manager.existing("durable", char)["transcript_summary"])["ranges"][0]
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            assert EventArchive().process(store.db, "archive", 100, 10) == 1
        store.close()
        store = StoreConnection(sqlite3.connect(path))
        assert recent_event_rows(store, "100", char["id"], limit=1)[0]["id"] == "new"
        assert not event_row(store, "other", char["id"], "old")
        assert not event_row(store, "100", "another", "old")
        page = read_turn(originals, ref["first"], revision=ref["first_revision"], validate=lambda: None)
        assert page["available"] and "周五再核对" in page["text"]
        manager = ContextManager(settings, store, provider)

        def revoked():
            raise PermissionError("来源授权已撤回")

        with pytest.raises(PermissionError):
            read_turn(lambda: pytest.fail("撤权后不得解包"), ref["first"], revision=ref["first_revision"], validate=revoked)
        with pytest.raises(PermissionError):
            await project(manager, char, originals(), validate=revoked)
        assert len(provider.inputs) == 1
        store.execute("UPDATE browsing_event_archive SET digest=zeroblob(32) WHERE event_id='old'")
        with pytest.raises(ValueError, match="校验失败"):
            originals()
    finally:
        store.close()
