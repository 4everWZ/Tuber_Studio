"""Isolated social timeline, without publisher access or model traffic."""

import httpx
import pytest

from tests.support.social_channels import receive
from tests.support.social_channels import social_ready as social_ready
from tests.support.social_channels import social_studio as social_studio
from tuber_studio.agent.social.history import prepare_decision
from tuber_studio.agent.social.models import Decision
from tuber_studio.core.social import Inbound
from tuber_studio.persona.interaction import Interaction


async def test_cross_day_reference_survives_interleaved_group_and_is_rechecked(ready, monkeypatch):
    state, service, wire, _ = ready
    runtime = state.runtime
    source = Inbound(id="question", scope="group", peer="room", sender="one", mentioned=True,
                     text="语音模型的测试结果如何？", at=86340)
    key, mid = receive(service, source)
    thread, account = service.conversation(key)
    interaction = Interaction(service.store)
    interaction.decide(channel=thread["channel"], account=service.scope()[0], character=runtime.character["id"],
                       thread=key, actor=source.sender, event=source.id, text=source.text, addressed=True,
                       proposed="silence", signals={"topic": "语音测试", "pending": True})
    receive(service, source.model_copy(update={"peer": "other", "text": "另一房间的原话"}))
    for i in range(18):
        receive(service, source.model_copy(update={"id": str(i), "sender": "two", "text": f"游戏安排 {i}"}))
    _, current_id = receive(service, source.model_copy(update={"id": "later", "quote": "question",
                                                                "text": "这个呢？", "at": 86460}))
    current = service.message(current_id)
    payload, audit = service.context(thread, account, current)
    history = payload["conversation"]
    assert len(history) == 19 and history[0]["source"] == mid and history[0]["referenced"]
    assert history[0]["pending"] and history[0]["topic"]
    assert "另一房间" not in str(payload)
    measured = []

    class Provider:
        uses_model_card = True
        capacity_window = 8192

        async def count_json_tokens(self, items, schema, *, max_tokens):
            measured.append(items)
            assert schema["title"] == "Decision" and max_tokens == 768
            return 3000

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "operation_llm", Provider())
        messages = await prepare_decision(runtime, {"role": "system", "content": "判断"}, payload,
                                          Decision.model_json_schema(), 768)
    assert messages == measured[-1] and source.text in messages[-1]["content"]
    assert "游戏安排 17" in str(messages) and "另一房间" not in str(messages)
    assert not wire.calls
    service.check_audit(thread, account, audit)
    service.mark(mid, "blocked")
    with pytest.raises(ValueError, match="原文"):
        service.check_audit(thread, account, audit)


async def test_unverified_and_private_derived_output_cannot_resurface(ready):
    _, service, wire, _ = ready
    source = Inbound(id="start", scope="direct", peer="one", sender="one", text="前文")
    key, mid = receive(service, source)
    thread, account = service.conversation(key)
    for state, audit in (("verified", {"sharing": {"private": True}}), ("uncertain", {})):
        out = service.retain(thread, account, mid, "不能回流的原文", audit, state=state)
        service.store.execute("UPDATE social_messages SET receipt='receipt' WHERE id=?", (out,))
    _, current = receive(service, source.model_copy(update={"id": "later", "text": "后续"}))
    payload, _ = service.context(thread, account, service.message(current))
    assert len(payload["conversation"]) == 2
    assert payload["conversation"][-1]["unavailable"] and "不能回流" not in str(payload)
    assert not wire.calls


async def test_timeline_seek_topic_and_off_page_draft_source(ready, studio, settings):
    state, service, wire, _ = ready
    app, _ = studio
    source = Inbound(id="question", scope="group", peer="room", sender="one", mentioned=True,
                     text="语音模型的测试结果如何？", at=86340)
    key, mid = receive(service, source)
    t, a = service.conversation(key)
    _, foreign = receive(service, source.model_copy(update={"peer": "other"}))
    _, other = receive(service, source.model_copy(update={"id": "side", "text": "去哪里旅行"}))
    _, reply = receive(service, source.model_copy(update={"id": "reply", "text": "这个呢？", "quote": source.id, "at": 86460}))
    _, later = receive(service, source.model_copy(update={"id": "day2", "text": "继续看语音测试", "at": 86490}))
    for event in (source.id, "day2"):
        Interaction(service.store).decide(
            channel=t["channel"], account=service.scope()[0], character=state.runtime.character["id"],
            thread=key, actor=source.sender, event=event, text=source.text, addressed=True,
            proposed="silence", signals={"topic": "语音测试", "pending": True},
        )
    draft = service.retain(t, a, mid, "还在测试", {})
    path = f"/api/v1/operations/social/conversations/{key}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        headers={"Authorization": "Bearer " + settings.admin_token},
    ) as client:
        latest = (await client.get(path, params={"limit": 2})).json()
        assert [m["id"] for m in latest["messages"]] == [later, draft]
        assert latest["before"] == later and not latest["after"]
        assert [m["id"] for m in latest["originals"]] == [mid]
        older = (await client.get(path, params={"before": latest["before"], "limit": 2})).json()
        assert [m["id"] for m in older["messages"]] == [other, reply]
        again = (await client.get(path, params={"after": older["after"], "limit": 2})).json()
        assert again == latest
        topic = (await client.get(path, params={"topic": reply})).json()
        assert [m["id"] for m in topic["messages"]] == [mid, reply, later, draft]
        assert topic["messages"][0]["has_draft"] and topic["messages"][0]["topic_source"] == mid
        for params in ({"topic": foreign}, {"before": foreign}, {"after": other, "topic": mid}):
            assert (await client.get(path, params=params)).status_code == 409
        service.mark(draft, "uncertain")
        updated = service.thread(key, topic=mid)
        assert updated.conversation.timeline_revision != latest["conversation"]["timeline_revision"]
        assert updated.messages[0].has_submission and not updated.messages[0].has_draft
        service.mute(key, True)
        assert (await client.get(path, params={"topic": mid})).status_code == 409
    assert not wire.calls
