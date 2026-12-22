"""Verify actual input projected to public channels, not just the underlying saved-memory store."""

import json
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from tests.support.operations_helpers import BV, finished, prepared_row
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.models import Reply
from tuber_studio.core.store import StoreConnection
from tuber_studio.infra.inference.responses_provider import ResponseTurn
from tuber_studio.operations.channels.comments.turns import generate_native_comment_reply
from tuber_studio.operations.channels.direct_messages.turns import generate_native_dm_reply
from tuber_studio.operations.kernel.tools import OperationToolSession
from tuber_studio.persona.memory.daily import MemoryChanged
from tuber_studio.persona.memory.fictional_life import FictionalLifeService, LifeSource
from tuber_studio.persona.memory.projection import automatic_public_memory
from tuber_studio.persona.memory.unified import UnifiedMemoryStore, execute_saved_memory_tool

PUBLIC = "观星手册的封面是琥珀色"
PRIVATE = "号主抽屉里的私人日记"
RECIPIENT_ONLY = "访客仅在私信告知的琉璃气球"


def _seed(browsing):
    runtime = browsing.runtime
    browsing.discovery.remember_account("100")
    scope = runtime.memory_organizer.scope()
    runtime.unified_memory.add_memory(PRIVATE, scope="owner", character_id=scope[1])
    item = runtime.unified_memory.add_memory(PUBLIC, scope="public", character_id=scope[1])
    # Old operator tool versions wrote private session facts directly into public saved memory.
    runtime.store.execute("INSERT INTO memories(id,scope,character_id,content,source,created_at,updated_at) "
                          "VALUES('legacy-dm','public',?,?,'direct_message',1,1)",
                          (scope[1], RECIPIENT_ONLY))
    return scope, item


@pytest.mark.parametrize("channel", ["structured", "native", "imported", "dm", "dm_structured", "live"])
async def test_real_model_input_respects_switch_and_revokes_pending_audit(browsing, monkeypatch, channel):
    runtime = browsing.runtime
    row = await prepared_row(browsing)
    scope, item = _seed(browsing)
    for i in range(18):
        runtime.unified_memory.add_memory(f"旁支旧事：橘猫偷吃面包{i}", scope="public", character_id=scope[1])
    char = runtime.character
    captures = []

    async def create(messages, **kwargs):
        captures.append(json.dumps(messages, ensure_ascii=False))
        if channel == "dm":
            assert not {"save_memory", "search_web"} & {tool["name"] for tool in kwargs["tools"]}
        return ResponseTurn("offline", (), "今天可以一起看星星。", {"id": "offline"})

    async def structured(messages, schema, **kwargs):
        captures.append(json.dumps(messages, ensure_ascii=False))
        if channel == "dm_structured":
            return {"text": "今天可以一起看星星。", "reason": "聊天气", "reply_to": [1], "handled": []}
        return {"action": "reply_public", "text": "今天可以一起看星星。", "reason": "specific_detail",
                "explanation": "聊天气"}

    async def live(messages, *args):
        captures.append(json.dumps(messages, ensure_ascii=False))
        return Reply(spoken_text="今天可以一起看星星。")

    if channel in {"structured", "dm_structured"}:
        monkeypatch.setattr(runtime.operation_llm, "generate_json", structured)
    elif channel == "live":
        monkeypatch.setattr(runtime.llm, "generate", live)
    else:
        monkeypatch.setattr(runtime, "operation_responses", SimpleNamespace(create=create), raising=False)
    browsing.comments.import_items(BV, [{
        "comment_id": "601", "thread_id": "601", "content": "今晚观星手册放哪了？",
        "display_name": "观众", "platform_user_id": "300",
    }])
    record = browsing.store.one("SELECT * FROM comments WHERE video_id=? AND comment_id='601'", (BV,))

    async def run(i):
        event = {"event_id": f"input-{i}", "account_id": "100", "text": "今晚观星手册放哪了？"}
        if channel == "imported":
            _, check = await generate_native_comment_reply(browsing.comments, record, char, event, {}, "100")
        elif channel in {"dm", "dm_structured"}:
            draft = {"id": "dm1", "account_id": "100", "platform_user_id": "300", "display_name": "观众",
                     "platform": "bilibili"}
            event.update(recipient_uid="300", conversation=[],
                         conversation_sha256="stub",
                         open_messages=[{"origin": "viewer", "message_id": "m1", "text": "今晚观星手册放哪了？"}])
            if channel == "dm":
                _, check = await generate_native_dm_reply(browsing.messages, draft, char, event, {}, {1: "m1"}, {})
            else:
                _, check = await browsing.messages._reply_to_conversation(draft, char, event, {}, {1: "m1"}, {})
        elif channel == "live":
            _, check = await runtime.generate_reply("live:test", char, event)
        else:
            context = {"source": {"comment_id": str(601 + i), "text": "今晚观星手册放哪了？", "author_uid": "300"},
                       "target": {"bvid": BV, "oid": "42", "root": "601", "parent": str(601 + i)},
                       "addressing": {"source_mentions": [{"uid": "100", "name": "本账号"}]}}
            reply = await browsing.decisions._response(
                row, None, context, {"public:" + str(601 + i)}, "reply_public", {"lock_wait_seconds": 0},
            )
            check = reply._memory_audit or {}
        return check

    first = await run(0)
    assert "橘猫偷吃面包" not in captures[-1]
    assert PUBLIC in captures[-1] and PRIVATE not in captures[-1] and RECIPIENT_ONLY not in captures[-1]
    assert item["id"] in first["public_saved"]["items"] and "public_saved" not in captures[-1]
    runtime.validate_memory_delivery(first)
    runtime.daily_memory.set_preference(scope, False)
    with pytest.raises(MemoryChanged):
        runtime.validate_memory_delivery(first)
    with monkeypatch.context() as guard:
        guard.setattr(runtime.unified_memory, "for_prompt", lambda *a, **kw: pytest.fail("关闭后仍发起自动读取"))
        disabled = await run(1)
    assert "public_saved" not in disabled and PUBLIC not in captures[-1] and PRIVATE not in captures[-1]
    assert RECIPIENT_ONLY not in captures[-1]
    assert runtime.unified_memory.get(item["id"])["content"] == PUBLIC
    runtime.daily_memory.set_preference(scope, True)
    with pytest.raises(MemoryChanged):
        runtime.validate_memory_delivery(first)
    renewed = await run(2)
    assert PUBLIC in captures[-1] and RECIPIENT_ONLY not in captures[-1] and len(captures) == 3
    runtime.unified_memory.update_memory(item["id"], scope="owner")
    with pytest.raises(MemoryChanged):
        runtime.validate_memory_delivery(renewed)
    assert not browsing.adapter.sent


async def test_account_role_switch_and_mutation_during_live_input(browsing, monkeypatch):
    runtime = browsing.runtime
    scope, item = _seed(browsing)
    projection = automatic_public_memory(runtime, scope, "live")
    assert projection.items and not automatic_public_memory(runtime, ("200", *scope[1:]), "live").items

    async def reply(messages, *args):
        assert PUBLIC in str(messages)
        runtime.unified_memory.delete_memory(item["id"])
        return Reply(spoken_text="天晴适合观星。")

    monkeypatch.setattr(runtime.llm, "generate", reply)
    with pytest.raises(MemoryChanged, match="公开记忆"):
        await runtime.generate_reply("live:revoked", runtime.character, {"event_id": "evt", "text": "观星手册是什么颜色？"})
    browsing.store.save_character(runtime.character | {"id": "another-role", "name": "另一角色"})
    browsing.store.activate("another-role")
    with pytest.raises(ValueError, match="角色已切换"):
        runtime.validate_memory_delivery(projection.audit)
    assert not automatic_public_memory(runtime, scope, "comment").items


async def test_video_topics_and_production_share_the_preference(browsing, tmp_path):
    from tuber_studio.agent.skills.creation.sources import PublicExperiences
    from tuber_studio.agent.skills.remotion_video import RemotionVideoSkill
    from tuber_studio.core.video_creation import Creator

    runtime = browsing.runtime
    scope, item = _seed(browsing)
    await prepared_row(browsing)
    skill = RemotionVideoSkill(runtime, browsing.store, browsing=browsing, renders_root=tmp_path)
    topics = PublicExperiences(runtime)
    for enabled in (True, False, True):
        runtime.daily_memory.set_preference(scope, enabled)
        selected = topics.topics(Creator(*scope), item["updated_at"] + 1)
        _, memories = skill._public_candidates_and_memories(topic="观星", candidate_bvids=[], character_id=scope[1])
        assert (PUBLIC in str(selected)) is enabled and (PUBLIC in str(memories)) is enabled
        assert PRIVATE not in str(selected) + str(memories)
        assert RECIPIENT_ONLY not in str(selected) + str(memories)


async def test_private_tool_execution_fails_closed_even_when_manually_invoked(browsing):
    runtime = browsing.runtime
    scope, item = _seed(browsing)
    invoked = []

    async def search(query):
        invoked.append(query)
        return []

    session = OperationToolSession(channel="direct_message", character=runtime.character, account_id="100",
                                   store=runtime.store, unified_memory=runtime.unified_memory, search_fn=search)
    denied = await session.execute("save_memory", {"content": RECIPIENT_ONLY})
    assert not denied["ok"] and denied["reason"] == "private_session_memory"
    denied = await session.execute("search_web", {"query": RECIPIENT_ONLY})
    assert not denied["ok"] and denied["reason"] == "private_session_search" and invoked == []
    direct = execute_saved_memory_tool(runtime.unified_memory, "save_memory", {"content": RECIPIENT_ONLY},
                                       source="direct_message", scope="public", character_id=scope[1])
    assert not direct["ok"]
    lookup = await session.execute("recall_history", {"query": RECIPIENT_ONLY})
    assert RECIPIENT_ONLY not in str(lookup["items"])
    assert runtime.store.one("SELECT COUNT(*) AS n FROM memories WHERE content=?", (RECIPIENT_ONLY,))["n"] == 1
    assert runtime.unified_memory.find_duplicate(RECIPIENT_ONLY, scope="public", character_id=scope[1]) is None
    assert runtime.unified_memory.for_prompt("public", character_id=scope[1]) == [item]


async def test_restart_quarantines_legacy_sources_and_cached_derivatives(browsing):
    runtime = browsing.runtime
    browsing.discovery.remember_account("100")
    scope = runtime.memory_organizer.scope()
    store, char = runtime.store, runtime.character
    saved = runtime.unified_memory
    suspect = saved.add_memory(RECIPIENT_ONLY, scope="public", character_id=scope[1])
    derived = saved.add_memory("历史改写后的气球", scope="public", character_id=scope[1], source="dreaming")
    manual = saved.add_memory(PUBLIC, scope="public", character_id=scope[1])
    other = saved.add_memory("别的角色的记忆", scope="public", character_id="other", source="dreaming")
    old_audit = automatic_public_memory(runtime, scope, "comment").audit
    now = datetime(2026, 12, 18, 4, tzinfo=UTC)
    async def generate(_):
        return {"event": "含私信信息的虚构经历", "next_intent": "后续仍然复述"}
    life = runtime.fictional_life
    record = await life.advance(account_id="100", character=char, now=now, timezone="Asia/Taipei",
                                generator=generate, still_authorized=lambda: True,
                                sources=(LifeSource(id="public_memory:" + suspect["id"], text=RECIPIENT_ONLY, scope="public"),))
    assert life.snapshot(account_id="100", character_id=scope[1], public=True)["events"]
    store.execute("UPDATE memories SET source='direct_message',created_at=1,updated_at=1 WHERE id=?", (suspect["id"],))
    store.execute("UPDATE memories SET created_at=2,updated_at=2 WHERE id IN (?,?)", (derived["id"], other["id"]))
    path = store.one("PRAGMA database_list")["file"]
    restarted = StoreConnection(sqlite3.connect(path))
    try:
        memory = UnifiedMemoryStore(restarted)
        assert memory.for_prompt("public", character_id=scope[1]) == [manual]
        assert memory.for_prompt("public", character_id="other")[0]["id"] == other["id"]
        assert memory.get(suspect["id"])["content"] == RECIPIENT_ONLY
        assert memory.get(derived["id"])["content"] == derived["content"]
        denied = execute_saved_memory_tool(memory, "update_memory", {"memory_id": suspect["id"], "active": True},
                                           scope="public", character_id=scope[1])
        assert not denied["ok"] and denied["item"] is None
        assert next(row for row in memory.list_memories() if row["id"] == suspect["id"])["quarantined"]
        with pytest.raises(ValueError, match="来源待核验"):
            memory.update_memory(suspect["id"], active=True)
        memory.update_memory(suspect["id"], scope="owner")
        assert not memory.for_prompt("owner", character_id=scope[1])
        story = FictionalLifeService(restarted)
        assert not story.public_sources(scope[1], scope[2], account_id="100", bound_ids=("fictional_life:" + record["event_id"],))
        assert story.snapshot(account_id="100", character_id=scope[1]) == {"fictional": True, "events": [], "next_intent": ""}
    finally:
        restarted.close()
    with pytest.raises(MemoryChanged):
        runtime.validate_memory_delivery(old_audit)


@pytest.mark.parametrize("withdraw", ["before_send", "after_delivery"])
async def test_publication_rechecks_memory_at_dispatch_and_keeps_confirmed_receipt(browsing, withdraw):
    scope, saved = _seed(browsing)
    saved = browsing.runtime.unified_memory.add_memory("盐水实验时观察浮力", scope="public", character_id=scope[1])
    await finished(browsing, preview=True)
    intent = browsing.intents()[0]
    check = intent["target"]["memory_audit"]
    assert saved["id"] in check["public_saved"]["items"]
    browsing.review(intent["id"], "approve")
    if withdraw == "before_send":
        browsing.runtime.daily_memory.set_preference(scope, False)
        with pytest.raises(MemoryChanged):
            await browsing.publish(intent["id"])
        assert not browsing.adapter.sent
        assert not browsing.store.all("SELECT * FROM operation_write_attempts")
    else:
        delivered = await browsing.publish(intent["id"])
        browsing.runtime.daily_memory.set_preference(scope, False)
        row = browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (intent["id"],))
        assert row["status"] == "published" and json.loads(row["receipt"]) == delivered["receipt"]
        assert len(browsing.adapter.sent) == 1


async def test_structured_recall_is_read_only_once_and_revalidated(browsing, monkeypatch):
    row = await prepared_row(browsing)
    runtime = browsing.runtime
    _, item = _seed(browsing)
    calls = []

    async def structured(messages, schema, **kwargs):
        calls.append(json.dumps(messages, ensure_ascii=False))
        if len(calls) == 1:
            assert PUBLIC not in calls[-1] and "recall_public_memory" in str(schema)
            return {"action": "recall_public_memory", "query": "观星手册"}
        assert "recall_public_memory" not in str(schema)
        assert PUBLIC in calls[-1] and PRIVATE not in calls[-1] and RECIPIENT_ONLY not in calls[-1]
        return {"action": "reply_public", "text": "我想起来了，是琥珀色。", "reason": "specific_detail",
                "explanation": "之前看过的封面"}

    monkeypatch.setattr(runtime.operation_llm, "generate_json", structured)
    context = {"source": {"comment_id": "601", "text": "上次的书是什么颜色？", "author_uid": "300"},
               "target": {"bvid": BV, "oid": "42", "root": "601", "parent": "601"}}
    reply = await browsing.decisions._response(
        row, None, context, {"public:601"}, "reply_public", {"lock_wait_seconds": 0},
    )
    assert len(calls) == 2 and not browsing.adapter.sent
    assert item["id"] in reply._memory_audit["public_saved"]["items"]
    runtime.unified_memory.delete_memory(item["id"])
    with pytest.raises(MemoryChanged):
        runtime.validate_memory_delivery(reply._memory_audit)


async def test_same_work_impression_is_shared_without_carrying_over_other_floors(browsing):
    from tuber_studio.persona.memory import facts
    from tuber_studio.persona.memory.fts_index import EpisodicFtsIndex

    scope, _ = _seed(browsing)
    runtime = browsing.runtime
    await finished(browsing, preview=True)
    row = runtime.store.one("SELECT * FROM browsing_video_progress WHERE bvid=?", (BV,))
    key = f"{scope[0]}:{scope[1]}:{BV}"
    story = runtime.unified_memory.add_memory(
        "我当时没看懂玻璃杯底部的反光", scope="public", character_id=scope[1], source="dreaming",
    )
    with runtime.store.db:
        facts.attach(runtime.store.db, story["id"], dict(
            source_kind="watched_video", source_key=key, account_id=scope[0], occurred_at=row["updated_at"],
            text="杯底的画面",
        ), "impression", "add")
    original = automatic_public_memory(runtime, scope, "comment", cues="", work=BV)
    assert [x["id"] for x in original.items] == [story["id"]]
    assert not automatic_public_memory(runtime, scope, "comment", cues="", work="another").items
    history = runtime.store.watch_history
    fields = dict(account_id=scope[0], character_id=scope[1], bvid=BV)
    assert history.progress(**fields)
    browsing.repo.save_main_decision(row, BV, {"action": "skip"})
    assert not history.progress(**fields, since=row["updated_at"] + .0001)
    EpisodicFtsIndex(runtime.store).delete_by_source("watched_video", key, tombstone=True)
    assert not history.progress(**fields)
    assert not history.search(scope[0], scope[1], identity=BV, day_ids=None, terms=[])
    assert not history.states(scope[0], scope[1], [BV])
    assert not automatic_public_memory(runtime, scope, "comment", cues="", work=BV).items
    assert browsing.repo.content_progress(row, BV)["read_state"] == row["read_state"]
    with pytest.raises(MemoryChanged):
        runtime.validate_memory_delivery(original.audit)


async def test_private_turn_can_request_one_audited_public_lookup(browsing, monkeypatch):
    runtime = browsing.runtime
    scope, _ = _seed(browsing)
    calls = []

    async def structured(messages, schema, **kwargs):
        calls.append(json.dumps(messages, ensure_ascii=False))
        if len(calls) == 1:
            assert "oneOf" in schema and PUBLIC not in calls[0]
            return {"action": "recall_public_memory", "query": "观星手册"}
        assert "oneOf" not in schema and PUBLIC in calls[1]
        return {"text": "琥珀色。", "reason": "回忆", "reply_to": [1], "handled": []}

    monkeypatch.setattr(runtime.operation_llm, "generate_json", structured)
    draft = {"id": "dm1", "account_id": "100", "platform_user_id": "300", "display_name": "观众",
             "platform": "bilibili"}
    event = {"event_id": "recall", "account_id": "100", "recipient_uid": "300", "conversation": [],
             "conversation_sha256": "stub", "text": "封皮什么颜色？",
             "open_messages": [{"origin": "viewer", "message_id": "m1", "text": "封皮什么颜色？"}]}
    reply, audit = await browsing.messages._reply_to_conversation(
        draft, runtime.character, event, {}, {1: "m1"}, {})
    assert reply.text == "琥珀色。" and len(calls) == 2
    assert all(PRIVATE not in body and RECIPIENT_ONLY not in body for body in calls)
    runtime.validate_memory_delivery(audit)
    runtime.daily_memory.set_preference(scope, False)
    with pytest.raises(MemoryChanged):
        runtime.validate_memory_delivery(audit)
