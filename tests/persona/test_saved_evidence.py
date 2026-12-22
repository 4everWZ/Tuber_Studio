"""Cross-entry regressions for temporal truth, blocked admission and source withdrawal."""

import time

import pytest
from fastapi.testclient import TestClient

from tuber_studio.app import create_app
from tuber_studio.persona.memory.dreaming import MemoryDreamingService
from tuber_studio.persona.memory.fts_index import EpisodicFtsIndex, record_game_milestone
from tuber_studio.persona.memory.unified import UnifiedMemoryStore


class Proposal:
    def __init__(self, key, text, *, target=None, category="milestone"):
        self.count = 0
        self.op = dict(action="merge" if target else "add", target_memory_id=target,
                       category=category, content=text, source_key=key)

    async def generate_json(self, messages, schema, **kwargs):
        self.count += 1
        return {"operations": [self.op]}


def event(store, index, text):
    record_game_milestone(store, source_key=f"event-{index}", summary=text, game_id="sandbox",
                          account_id="one", character_id="sample", scope="public",
                          occurred_at=10000 + index, index=False)


async def dream(store, llm, limit=100):
    return await MemoryDreamingService(store, unified=UnifiedMemoryStore(store, limit=limit)).run_once(
        scope="public", account_id="one", character_id="sample", llm=llm)


async def test_protected_capacity_resumes_original_after_reopening(store):
    saved = UnifiedMemoryStore(store)
    for i in range(100):
        saved.add_memory(f"保留 {i}", scope="public", character_id="sample", memory_id=str(i))
    event(store, 1, "第一次开门")
    llm = Proposal("event-1", "第一次开门")
    assert (await dream(store, llm))["actions_rejected"] == 1
    assert (await dream(store, llm))["status"] == "noop"
    assert llm.count == 1
    saved.update_memory("0", valid_until=time.time()-1)
    assert (await dream(store, llm))["actions_applied"] == 1
    assert llm.count == 2
    assert not store.all("SELECT * FROM dreaming_admission")
    assert saved.count_memories(scope="public", character_id="sample") == 100
    assert "0" in saved.unavailable_ids("public")


async def test_multiple_sources_tombstone_supersedes_prompt_and_no_promotion(store):
    saved = UnifiedMemoryStore(store)
    event(store, 1, "第一天")
    await dream(store, Proposal("event-1", "第一天"))
    item, = saved.for_prompt("public", character_id="sample")
    event(store, 2, "第二天")
    await dream(store, Proposal("event-2", "两天", target=item["id"]))
    detail, = saved.describe(saved.list_memories(), owner=True)
    assert [r["source_key"] for r in detail["evidence"]] == ["event-1", "event-2"]
    assert all(r["span"] and r["revision"] for r in detail["evidence"])
    assert "evidence" not in saved.describe([item])[0]
    EpisodicFtsIndex(store).delete_by_source("game_milestone", "event-2", tombstone=True)
    EpisodicFtsIndex(store).rebuild_from_store(clear_tombstones=True)
    with pytest.raises(ValueError):
        saved.update_memory(item["id"], active=True)
    assert not UnifiedMemoryStore(store).for_prompt("public", character_id="sample")
    assert not saved.describe(saved.list_memories(), owner=True)[0]["evidence"]
    private = saved.add_memory("私有", character_id="sample")
    saved.update_memory(private["id"], valid_from=time.time()+7200)
    assert not saved.for_prompt("owner", character_id="sample")
    with pytest.raises(ValueError):
        saved.update_memory(private["id"], valid_until=time.time())
    saved.update_memory(private["id"], valid_from=None)
    assert saved.for_prompt("owner", character_id="sample")


async def test_automatic_low_value_eviction_preserves_pinned_memory_and_history(store):
    saved = UnifiedMemoryStore(store, limit=2)
    for n in (1, 2):
        event(store, n, f"玩笑 {n}")
        await dream(store, Proposal(f"event-{n}", f"玩笑 {n}", category="joke"), 2)
    first = saved.find_duplicate("玩笑 1", scope="public", character_id="sample")
    saved.update_memory(first["id"], pinned=True)
    event(store, 3, "新目标")
    await dream(store, Proposal("event-3", "新目标", category="goal"), 2)
    assert {x["content"] for x in saved.for_prompt("public", character_id="sample")} == {"新目标", "玩笑 1"}
    assert [x["content"] for x in saved.list_memories() if x.get("retirement") == "capacity"] == ["玩笑 2"]


def test_manual_validity_and_revision_roundtrip(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        base = "/api/v1/persona/memories"
        item = client.post(base, json={"scope":"owner","content":"到周五为止"}).raise_for_status().json()
        path = base + "/" + item["id"]
        client.patch(path, json={"valid_until": 1234, "pinned": True}).raise_for_status()
        info = next(i for i in client.get(base).json()["items"] if i["id"] == item["id"])
        assert info["retirement"] == "expired" and info["revisions"][-1]["valid_until"] == 1234
        assert info["pinned"] and info["basis"] == "号主保存"
        client.patch(path, json={"valid_until":None, "content":"改为长期"}).raise_for_status()
        world = app.state.runtime.unified_memory
        item = world.get(item["id"])
        assert item["id"] not in world.unavailable_ids("owner")
        client.delete(path).raise_for_status()
        assert not world.store.one("SELECT * FROM saved_revisions WHERE memory_id=?", (item["id"],))


def test_one_ordinary_impression_per_day_reaches_bounded_steady_state(store):
    from tuber_studio.persona.memory import facts

    saved = UnifiedMemoryStore(store)
    limit = 10
    for day in range(1, 366):
        if day > limit:
            assert facts.retire_for_room(store, "public", "sample", limit)
        identity = saved.add_memory(f"普通印象 {day}", scope="public", character_id="sample", source="dreaming")["id"]
        with store.db:
            facts.attach(store.db, identity, {"source_kind": "watched_video", "source_key": str(day),
                         "occurred_at": day * 86400, "account_id": "account", "text": "ordinary"}, "impression", "new")
        if day in (30, 90, 365):
            assert store.one("SELECT COUNT(*) n FROM memories")["n"] == 2 * limit
            assert store.one("SELECT COUNT(*) n FROM saved_evidence")["n"] == 2 * limit
            assert store.one("SELECT COUNT(*) n FROM saved_revisions")["n"] <= 5 * limit
