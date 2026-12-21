"""The owner prompt sees only actual, independent time gaps from its granted history."""

import time

import pytest

from tests.support.fake_comment_assignment import Channel, bind_studio
from tuber_studio.agent.tasks.history import history_preference
from tuber_studio.agent.voice.private_call import call_world
from tuber_studio.app import create_app
from tuber_studio.core.store import dump
from tuber_studio.persona.memory.daily import MemoryChanged


async def test_world_gaps_distinguish_runtime_activity_and_current_owner_history(settings, monkeypatch):
    channel = Channel()
    app = create_app(settings, adapter=channel)
    state, runtime = app.state, app.state.runtime
    bind_studio(state, channel, monkeypatch)
    char, account = runtime.character, channel.account
    now = time.time()
    principal = runtime.tasks.identity.principal
    world = runtime.world_state

    def round_record(identity, when, *, preview=0, status="completed", viewed=1, role_version=None):
        runtime.store.execute(
            "INSERT INTO browsing_rounds(id,account_id,character_id,character_version,status,preview,config,metrics,"
            "created_at,updated_at,source_pipeline) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (identity, account, char["id"], role_version or char["version"], status, preview, "{}",
             dump({"viewed": viewed}), when - 10, when, "discovery"),
        )

    def owner_turn(identity, when, *, owner=principal, account_id=account, conversation=None, assistant_only=False):
        runtime.store.execute(
            "INSERT INTO operator_chat_turns VALUES(?,?,?,?,?,?)",
            (identity, char["id"], char["version"], "私聊原文", dump({"account_id": account_id, "owner_source": owner,
                "private": True, "conversation_id": conversation or char["id"], "assistant_only": assistant_only}), when),
        )

    def write_record(identity, when, *, automatic=1, status="published"):
        runtime.store.execute(
            "INSERT INTO account_writes(token,account_id,character_id,character_version,intent,channel,recipient,"
            "automatic,epoch,status,started_at,receipt) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (identity, account, char["id"], char["version"], identity, "comments", "200", automatic, 0, status, when,
             dump({"rpid": "500"}) if status == "published" else None),
        )

    try:
        assert not any(phrase in world.owner_context(char, account).context for phrase in ("停止运行", "上次记录到", "上次收到搭档"))
        runtime.store.set("system_runtime_heartbeat_at", now - 2 * 86400 - 100)
        runtime.daily_memory.check_and_record_downtime(char["id"], char["version"], now - 50)
        round_record("actual", now - 4 * 86400)
        round_record("preview", now - 200, preview=1)
        round_record("idle", now - 100, viewed=0)
        round_record("unstarted", now - 60, status="queued")
        round_record("other-version", now - 30, role_version=999)
        write_record("unknown", now - 20, status="uncertain")
        write_record("manual", now - 15, automatic=0)
        owner_turn("actual", now - 6 * 86400)
        owner_turn("other-owner", now - 60, owner="someone-else")
        owner_turn("other-account", now - 55, account_id="other")
        owner_turn("other-conversation", now - 45, conversation="other")
        owner_turn("outbound", now - 20, assistant_only=True)
        context = world.owner_context(char, account)
        assert "上次工作台运行记录约 2 天" in context.text_context()
        assert "自主浏览或运营送达为4天" in context.text_context()
        assert "收到搭档发言为6天" in context.text_context()
        assert "私聊原文" not in context.text_context()
        voice, *_ = call_world(runtime, char, account)
        assert voice.text_context() == context.text_context()
        assert not world.owner_context(char, account, temporary=True).text_context()
        assert "收到搭档发言" not in world.owner_context(char, account, focused=True).text_context()
        assert "收到搭档发言" not in str(world.social_context(char, account, "qq", "other", channel="direct_message"))
        runtime.validate_memory_delivery(context.audit)

        history_preference(runtime, False)
        with pytest.raises(MemoryChanged):
            runtime.validate_memory_delivery(context.audit)
        assert "收到搭档发言" not in world.owner_context(char, account).text_context()
        history_preference(runtime, True)
        assert "收到搭档发言为6天" in world.owner_context(char, account).text_context()
        await state.operator_chat.clear()
        assert "收到搭档发言" not in world.owner_context(char, account).text_context()
        assert "自主浏览或运营送达为4天" in world.owner_context(char, account).text_context()
        write_record("recent", now - 22 * 3600)
        assert "上次记录到自主浏览" not in world.owner_context(char, account).text_context()
    finally:
        await runtime.close()
        await channel.close()
        runtime.store.close()
