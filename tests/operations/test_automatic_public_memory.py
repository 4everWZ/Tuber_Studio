"""Verify actual input projected to public channels, not just the underlying saved-memory store."""

import json
from types import SimpleNamespace

import pytest

from tests.support.operations_helpers import BV, finished, prepared_row
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.models import Reply
from tuber_studio.infra.inference.responses_provider import ResponseTurn
from tuber_studio.operations.channels.comments.turns import generate_native_comment_reply
from tuber_studio.operations.channels.direct_messages.turns import generate_native_dm_reply
from tuber_studio.persona.memory.daily import MemoryChanged
from tuber_studio.persona.memory.projection import automatic_public_memory

PUBLIC = "观星手册的封面是琥珀色"
PRIVATE = "号主抽屉里的私人日记"


def _seed(browsing):
    runtime = browsing.runtime
    browsing.discovery.remember_account("100")
    scope = runtime.memory_organizer.scope()
    runtime.unified_memory.add_memory(PRIVATE, scope="owner", character_id=scope[1])
    item = runtime.unified_memory.add_memory(PUBLIC, scope="public", character_id=scope[1])
    return scope, item


@pytest.mark.parametrize("channel", ["structured", "native", "imported", "dm", "dm_structured", "live"])
async def test_real_model_input_respects_switch_and_revokes_pending_audit(browsing, monkeypatch, channel):
    runtime = browsing.runtime
    row = await prepared_row(browsing)
    scope, item = _seed(browsing)
    char = runtime.character
    captures = []

    async def create(messages, **kwargs):
        captures.append(json.dumps(messages, ensure_ascii=False))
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
        "comment_id": "601", "thread_id": "601", "content": "今晚天晴吗？",
        "display_name": "观众", "platform_user_id": "300",
    }])
    record = browsing.store.one("SELECT * FROM comments WHERE video_id=? AND comment_id='601'", (BV,))

    async def run(i):
        event = {"event_id": f"input-{i}", "account_id": "100", "text": "今晚天晴吗？"}
        if channel == "imported":
            _, check = await generate_native_comment_reply(browsing.comments, record, char, event, {}, "100")
        elif channel in {"dm", "dm_structured"}:
            draft = {"id": "dm1", "account_id": "100", "platform_user_id": "300", "display_name": "观众",
                     "platform": "bilibili"}
            event.update(recipient_uid="300", conversation=[],
                         conversation_sha256="stub",
                         open_messages=[{"origin": "viewer", "message_id": "m1", "text": "今晚天晴吗？"}])
            if channel == "dm":
                _, check = await generate_native_dm_reply(browsing.messages, draft, char, event, {}, {1: "m1"}, {})
            else:
                _, check = await browsing.messages._reply_to_conversation(draft, char, event, {}, {1: "m1"}, {})
        elif channel == "live":
            _, check = await runtime.generate_reply("live:test", char, event)
        else:
            context = {"source": {"comment_id": str(601 + i), "text": "今晚天晴吗？", "author_uid": "300"},
                       "target": {"bvid": BV, "oid": "42", "root": "601", "parent": str(601 + i)},
                       "addressing": {"source_mentions": [{"uid": "100", "name": "本账号"}]}}
            reply = await browsing.decisions._response(
                row, None, context, {"public:" + str(601 + i)}, "reply_public", {"lock_wait_seconds": 0},
            )
            check = reply._memory_audit or {}
        return check

    first = await run(0)
    assert PUBLIC in captures[-1] and PRIVATE not in captures[-1]
    assert item["id"] in first["public_saved"]["items"] and "public_saved" not in captures[-1]
    runtime.validate_memory_delivery(first)
    runtime.daily_memory.set_preference(scope, False)
    with pytest.raises(MemoryChanged):
        runtime.validate_memory_delivery(first)
    with monkeypatch.context() as guard:
        guard.setattr(runtime.unified_memory, "for_prompt", lambda *a, **kw: pytest.fail("关闭后仍发起自动读取"))
        disabled = await run(1)
    assert "public_saved" not in disabled and PUBLIC not in captures[-1] and PRIVATE not in captures[-1]
    assert runtime.unified_memory.get(item["id"])["content"] == PUBLIC
    runtime.daily_memory.set_preference(scope, True)
    with pytest.raises(MemoryChanged):
        runtime.validate_memory_delivery(first)
    renewed = await run(2)
    assert PUBLIC in captures[-1] and len(captures) == 3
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
        await runtime.generate_reply("live:revoked", runtime.character, {"event_id": "evt", "text": "天气怎样？"})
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


@pytest.mark.parametrize("withdraw", ["before_send", "after_delivery"])
async def test_publication_rechecks_memory_at_dispatch_and_keeps_confirmed_receipt(browsing, withdraw):
    scope, saved = _seed(browsing)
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
