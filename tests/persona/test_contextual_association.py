import time

import pytest

from tests.support.fake_providers import OfflineChat
from tuber_studio.core.retention import RetentionManager
from tuber_studio.persona.context.manager import ContextManager
from tuber_studio.persona.memory import facts
from tuber_studio.persona.memory.association import associate, message_cues, work_cues
from tuber_studio.persona.memory.fts_index import EpisodicFtsIndex
from tuber_studio.persona.memory.unified import UnifiedMemoryStore


def test_routing_and_common_series_do_not_link_unrelated_episodes():
    notes = [{"content": f"@小船长 视频 海岛日记 第{i}期"} for i in range(6)]
    cues = work_cues("回复 @小船长 : 有点意思", {"title": "海岛日记 今天观察海星"})
    assert "小船长" not in cues
    assert not associate(notes, cues)
    notes[-1]["content"] += " 观察海星"
    assert associate(notes, cues) == notes[-1:]


def test_interest_and_emotion_only_reorder_relevant_notes():
    notes = [{"id": "1", "content": "珊瑚礁东侧"},
             {"id": "2", "content": "珊瑚礁西侧", "tags": ["happy"]},
             {"id": "3", "content": "地下洞穴", "tags": ["happy"]}]
    assert associate(notes, "珊瑚礁", limit=1) == notes[:1]
    assert associate(notes, "珊瑚礁", emotion="happy", limit=1) == notes[1:2]
    assert associate(notes, "珊瑚礁", interests={"2", "3"}) == [notes[1], notes[0]]


def test_only_present_evidence_and_no_fallback():
    notes = [{"content": "喜欢观察鹦鹉螺的结构"}, {"content": "在做盐水实验"}]
    cues = work_cues("", {"title": "观察鹦鹉螺", "history": "盐水实验"})
    assert associate(notes, cues) == notes[:1]
    assert not associate(notes, "你好")
    assert not associate(notes, "")
    assert not associate(notes, cues, characters=3)
    assert associate(notes * 3, cues) == notes[:1]
    assert associate(notes, message_cues({"open_messages": [
        {"origin": "viewer", "text": "盐水实验"}, {"origin": "self", "text": "鹦鹉螺"},
    ]})) == notes[1:]


@pytest.mark.parametrize("days", [30, 90, 365])
def test_dialogue_lifecycle_under_daily_ingest(settings, store, days):
    ContextManager(settings, store, OfflineChat())
    retention = RetentionManager(settings, store)
    index = EpisodicFtsIndex(store)
    saved = UnifiedMemoryStore(store)
    now = int(time.time()) + 0.0000006
    item = saved.add_memory("我喜欢装配小型折射镜", scope="owner", character_id="c", source="dreaming")
    facts.attach(store.db, item["id"], dict(
        source_kind="owner_chat_turn", source_key="0", account_id="a", occurred_at=now - days * 86400,
        text="折射镜是第一次亲手组装的",
    ), "impression", "add")
    store.db.commit()
    store.execute("""CREATE TABLE IF NOT EXISTS operator_chat_turns (
        request_id TEXT PRIMARY KEY, character_id TEXT NOT NULL, character_version INTEGER NOT NULL,
        message TEXT NOT NULL, result TEXT NOT NULL, created_at REAL NOT NULL)""")
    with store.db:
        store.db.executemany("INSERT INTO operator_chat_turns VALUES(?, 'c', 1, ?, ?, ?)", [
            (str(day), f"手工组装记录{day}", '{"account_id":"a"}', now - (days-day)*86400) for day in range(days)
        ])
    for day in range(days):
        index.index_entry(source_kind="owner_chat_turn", source_key=str(day), scope="owner",
                          content=f"手工组装记录{day}", character_id="c", occurred_at=now - (days-day)*86400)
    index.index_entry(source_kind="watched_video", source_key="work", scope="public",
                      content="海底观察", character_id="c", occurred_at=now - 400*86400)
    before = retention.preview(now=now)
    assert before["counts"]["memory_episodic_entries"] == days - 30
    retention.cleanup(now=now)
    assert store.one("SELECT count(*) AS n FROM operator_chat_turns")["n"] == 30
    assert index.count_entries() == 31
    if index.fts5_available:
        assert store.one("SELECT count(*) AS n FROM memory_episodic_fts")["n"] == 31
    assert index.rebuild_from_store()["owner_chat_turn"] == 30
    if days > 30:
        assert not store.one("SELECT 1 FROM memory_episodic_entries WHERE source_key='0'")
    assert saved.for_prompt("owner", character_id="c", account_id="a")
    assert not saved.for_prompt("owner", character_id="c", account_id="b")
    index.delete_by_source("owner_chat_turn", "0", tombstone=True)
    assert not saved.for_prompt("owner", character_id="c", account_id="a")


def test_turnover_only_removes_old_retired_automatic_impressions(store):
    memory = UnifiedMemoryStore(store, limit=2)
    fixed = memory.add_memory("手工保留的约定", scope="public", character_id="c")
    fixed_id = fixed["id"]
    for i in range(20):
        item = memory.add_memory(f"旧画面感想{i}", scope="public", character_id="c", source="dreaming")
        with store.db:
            facts.attach(store.db, item["id"], dict(
                source_kind="watched_video", source_key=str(i), account_id="a", occurred_at=i, text="观察",
            ), "impression", "add")
            assert facts.retire_for_room(store, "public", "c", memory.limit)
    assert memory.get(fixed_id)["active"]
    assert store.one("SELECT COUNT(*) AS n FROM memories")["n"] == 3
    assert store.one("SELECT COUNT(*) AS n FROM saved_evidence")["n"] == 2
    assert store.one("SELECT COUNT(*) AS n FROM saved_revisions")["n"] <= 5


def test_migration_cannot_trust_an_orphaned_index_for_account_binding(store):
    index = EpisodicFtsIndex(store)
    memory = UnifiedMemoryStore(store)
    item = memory.add_memory("过去的公开观察", scope="public", character_id="c", source="dreaming")
    index.index_entry(source_kind="watched_video", source_key="record", scope="public",
                      account_id="a", content="原始观察", character_id="c")
    with store.db:
        facts.attach(store.db, item["id"], dict(
            source_kind="watched_video", source_key="record", occurred_at=1, text="原始观察",
        ), "impression", "add")
        store.db.execute("ALTER TABLE saved_evidence DROP COLUMN account_id")
    restored = UnifiedMemoryStore(store)
    assert restored.get(item["id"])["active"]
    assert not restored.for_prompt("public", character_id="c", account_id="a")
    assert not restored.for_prompt("public", character_id="c", account_id="b")
