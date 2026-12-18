"""Exercise the same owner binding at chat generation, observation and voice ticket creation."""

from uuid import uuid4

import pytest
from fastapi import HTTPException

from tuber_studio.agent.chat import OperatorChat
from tuber_studio.agent.chat.models import ChatIntent, ChatTurn
from tuber_studio.agent.tasks.history import history_preference
from tuber_studio.agent.voice import private_call
from tuber_studio.app import create_app
from tuber_studio.core.models import Reply
from tuber_studio.core.store import editable_character
from tuber_studio.persona.runtime.models import (
    CandidateBelief,
    ObserverResult,
    RelationshipState,
    SemanticEvent,
)


@pytest.fixture
async def private_channels(settings, monkeypatch):
    app = create_app(settings)
    runtime = app.state.runtime
    await runtime.open()
    calls, observations = [], []
    account = {"uid": "7001"}

    class ChatProvider:
        uses_model_card = False
        config = {"max_tokens": 1024}

        async def close(self):
            pass

        async def generate_text_stream(self, messages, *, on_content=None, **kwargs):
            calls.append(messages)
            reply = "在呢，慢慢聊。"
            if on_content:
                on_content(reply)
            return reply

        async def generate(self, messages, *args, **kwargs):
            calls.append(messages)
            return Reply(spoken_text="在呢，慢慢聊。")

    async def mint(*args):
        return "test-ticket"

    monkeypatch.setattr(private_call, "private_service", lambda settings: ("https://voice.example", "test-key"))
    monkeypatch.setattr(private_call, "mint_ticket", mint)
    monkeypatch.setattr(runtime.account, "display_account_id", lambda: account["uid"])
    monkeypatch.setattr(runtime.persona_runtime.observer, "schedule_post_turn", lambda **kwargs: observations.append(kwargs))
    runtime.chat_llm = ChatProvider()
    chat = OperatorChat(runtime, runtime.store, runtime.browsing, app.state.dynamics)

    async def text(*, temporary=False):
        await chat.send(ChatTurn(
            request_id=uuid4(), message="来随便聊聊。", temporary=temporary, intent=ChatIntent(action="chat"),
        ))
        return calls[-1][-2]["content"]

    async def voice(*, temporary=False):
        ticket = await private_call.create_call_ticket(
            "http://127.0.0.1", "", runtime, chat, private_call.CallOptions(temporary=temporary),
        )
        return ticket["instructions"]

    try:
        assert runtime.tasks.scope()[0] == account["uid"]
        yield runtime, account, text, voice, observations
    finally:
        await runtime.close()
        await app.state.bilibili_account.adapter.close()
        app.state.store.close()


def _observation():
    return ObserverResult(
        events=[SemanticEvent(event_type="USER_EXPRESSED_FATIGUE", confidence=1.0)],
        candidate_beliefs=[
            CandidateBelief(claim="喜欢听雨", explicit_user_stated=True, confidence=1.0),
            CandidateBelief(claim="疑似喜欢晴天"),
        ],
    )


async def test_verified_owner_relation_follows_active_account_in_both_directions(private_channels):
    runtime, account, text, voice, observations = private_channels
    runtime.store.replace_character(editable_character(runtime.character) | {
        "bilibili_owner": {"uid": "123", "name": "示例号主"},
    })
    character = runtime.character["id"]
    user = runtime.store.ensure_user("bilibili", "123", "示例号主")
    runtime.store.execute("INSERT OR REPLACE INTO relations VALUES(?,?,?)", (
        character, user, RelationshipState(tier="HOSTILE").model_dump_json(),
    ))
    for uid, tier in (("7001", "WARY"), ("7002", "CLOSE")):
        runtime.store.execute("INSERT OR REPLACE INTO account_relations VALUES(?,?,?,?)", (
            uid, character, user, RelationshipState(tier=tier).model_dump_json(),
        ))

    assert f"关系({runtime.relationships.stage('WARY')})" in await text()
    assert f"关系={runtime.relationships.stage('WARY')}" in await voice()
    observations[-1]["on_result"](_observation())
    assert "对方疲惫" in await voice()
    account["uid"] = "7002"
    call = await voice()
    assert f"关系={runtime.relationships.stage('CLOSE')}" in call
    assert "喜欢听雨" not in call and "对方疲惫" not in call
    directive = await text()
    assert f"关系({runtime.relationships.stage('CLOSE')})" in directive
    assert "user_fatigue" not in directive
    account["uid"] = "7003"
    assert f"关系={runtime.relationships.stage('FAMILIAR')}" in await voice()
    assert f"关系({runtime.relationships.stage('FAMILIAR')})" in await text()
    account["uid"] = "7001"
    assert "喜欢听雨" in await voice()
    assert "user_fatigue" in await text()
    runtime.store.replace_character(editable_character(runtime.character) | {
        "bilibili_owner": {"uid": "456", "name": "示例号主"},
    })
    observations[-1]["on_result"](_observation())
    call = await voice()
    assert "喜欢听雨" not in call and "对方疲惫" not in call
    assert "user_fatigue" not in await text()
    assert not runtime.relationships.state_for(character, "bilibili", "456", account_id="7001").beliefs


async def test_unbound_owner_shares_studio_principal_only_in_authorized_turns(private_channels):
    runtime, account, text, voice, observations = private_channels
    runtime.store.replace_character(editable_character(runtime.character) | {"bilibili_owner": None})
    owner = runtime.tasks.identity.principal
    character = runtime.character["id"]
    await text()
    observations[-1]["on_result"](_observation())
    stored = runtime.relationships.state_for(character, "studio", owner, account_id=account["uid"])
    assert {b.status for b in stored.beliefs} == {"candidate", "verified"}
    call = await voice()
    assert "喜欢听雨" in call and "疑似喜欢晴天" not in call
    assert "对方疲惫" in call and "user_fatigue" in await text()
    scheduled = len(observations)

    async def assert_no_personalization(*, temporary):
        call = await voice(temporary=temporary)
        assert "喜欢听雨" not in call and "对方疲惫" not in call
        assert "user_fatigue" not in await text(temporary=temporary)
        assert len(observations) == scheduled

    await assert_no_personalization(temporary=True)
    runtime.daily_memory.set_preference(runtime.memory_organizer.scope(), False)
    await assert_no_personalization(temporary=False)
    runtime.daily_memory.set_preference(runtime.memory_organizer.scope(), True)
    runtime.relationships.apply_audience_opt_out(
        account["uid"], character, "studio", owner, enabled=False, source_id="test:forget",
    )
    await assert_no_personalization(temporary=False)


async def test_delayed_observation_cannot_write_after_account_or_consent_change(private_channels):
    runtime, account, text, voice, observations = private_channels
    runtime.store.replace_character(editable_character(runtime.character) | {"bilibili_owner": None})
    await text()
    account["uid"] = "7002"
    observations[-1]["on_result"](_observation())
    assert "对方疲惫" not in await voice()
    account["uid"] = "7001"
    await text()
    scope = runtime.memory_organizer.scope()
    runtime.daily_memory.set_preference(scope, False)
    runtime.daily_memory.set_preference(scope, True)
    observations[-1]["on_result"](_observation())
    assert not runtime.store.one("SELECT 1 FROM account_relations")
    assert "对方疲惫" not in await voice()


async def test_legacy_text_provider_keeps_owner_tier_with_or_without_transcripts(private_channels, monkeypatch):
    runtime, account, text, voice, _ = private_channels
    runtime.store.replace_character(editable_character(runtime.character) | {"bilibili_owner": None})
    user = runtime.store.ensure_user("studio", runtime.tasks.identity.principal, "示例号主")
    runtime.store.execute("INSERT OR REPLACE INTO account_relations VALUES(?,?,?,?)", (
        account["uid"], runtime.character["id"], user, RelationshipState(tier="WARY").model_dump_json(),
    ))
    monkeypatch.setattr(runtime.chat_llm, "generate_text_stream", None)
    monkeypatch.setattr(runtime.llm, "generate", runtime.chat_llm.generate)
    label = runtime.relationships.stage("WARY")
    assert f"关系={label}" in await voice()
    assert f"关系({label})" in await text()
    history_preference(runtime, False)
    assert f"关系({label})" in await text()
    assert f"关系({runtime.relationships.stage('FAMILIAR')})" in await text(temporary=True)


async def test_revoking_owner_relationship_before_delivery_discards_answer(private_channels, monkeypatch):
    runtime, _, text, _, observations = private_channels

    async def revoke(messages, **kwargs):
        runtime.daily_memory.set_preference(runtime.memory_organizer.scope(), False)
        return "旧作用域的文字"

    monkeypatch.setattr(runtime.chat_llm, "generate_text_stream", revoke)
    with pytest.raises(HTTPException) as exc:
        await text()
    assert exc.value.status_code == 409
    assert not observations and not runtime.store.one("SELECT 1 FROM operator_chat_turns")
