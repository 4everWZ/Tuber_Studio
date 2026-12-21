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


async def test_social_owner_contact_qq_wechat_recheck_unbind_and_summary_isolation(ready):
    from tests.support.social_channels import Wire
    from tuber_studio.agent.heartbeat.owner_contact import (
        VerifiedOwnerUtterance,
        get_cross_channel_owner_summary,
        ingest_verified_owner_utterance,
    )
    from tuber_studio.agent.social.models import SocialAccess, Update
    from tuber_studio.core.plugins import PluginMeta
    from tuber_studio.core.social import SocialProfile

    class _NamedChannel(Wire):
        def __init__(self, cid: str, platform: str):
            super().__init__()
            self.meta = PluginMeta(id=cid, name=cid, domain="channel", capabilities=["social"])
            self._cid = cid
            self._platform = platform

        def social_profile(self):
            return SocialProfile(
                id=self._cid, name=self._cid, platform=self._platform,
                capabilities=self.abilities, description="本地", webhook=True,
            )

    state, service, _, _ = ready
    runtime = state.runtime
    qq = _NamedChannel("qq", "qq")
    wechat = _NamedChannel("wechat", "wechat")
    service.registry.register(qq, replace=True)
    service.registry.register(wechat, replace=True)
    await service.login("qq", {})
    await service.login("wechat", {})
    policy = service.policy()
    policy.channels["qq"] = SocialAccess(capabilities=Wire.abilities, mode="auto")
    policy.channels["wechat"] = SocialAccess(capabilities=Wire.abilities, mode="auto")
    service.save_policy(Update(revision=service.revision(), policy=policy))
    runtime.operations.configure(
        {"enabled": True, "emergency": False},
        account_id=service.scope()[0],
        character=runtime.character,
    )

    # Real owner binding via challenge + prove on both QQ and WeChat.
    for ch, peer in (("qq", "owner-qq"), ("wechat", "owner-wx")):
        acct = service.connected(ch)
        service.ingest(acct, [Inbound(id=f"hi-{ch}", scope="direct", peer=peer, sender=peer, text="你好", at=1000.0)])
        thread = next(c for c in service.overview().conversations if c.channel == ch and c.peer == peer)
        challenge = service.challenge(thread.id)
        service.ingest(acct, [Inbound(id=f"prove-{ch}", scope="direct", peer=peer, sender=peer, text=challenge.code, at=1001.0)])

    await runtime.heartbeat.close()
    now = [10_000.0]
    runtime.heartbeat._clock = lambda: now[0]
    runtime.owner_contact._clock = lambda: now[0]
    runtime.heartbeat.configure({"quiet_hours_start": "", "quiet_hours_end": "", "surface_to_chat": False})
    service.configure_policy({"preferred_contact_channel": "qq"}, scope="persistent")

    # Create commitment via Chat; private raw text is NOT placed into approved cross-channel summary.
    comm = state.operator_chat.register_commitment(
        title="确认直播歌单",
        summary="开播前核对今晚歌单",
        due_at=now[0],
        followup_interval_seconds=3600,
        max_reminders=5,
        now=now[0],
    )
    summary = get_cross_channel_owner_summary(runtime)
    assert len(summary["commitments"]) == 1
    assert summary["commitments"][0]["title"] == "确认直播歌单"

    # Tick 1: real SocialService delivers reminder via QQ ONLY; WeChat gets 0 calls.
    await runtime.heartbeat.tick(snapshot={"account_id": service.scope()[0]})
    assert len(qq.calls) == 1 and len(wechat.calls) == 0

    # Tick 2: QQ returns uncertain -> next tick calls readback (recheck) and settles without duplicate send!
    now[0] += 3700.0
    qq.result = "uncertain"
    await runtime.heartbeat.tick(snapshot={"account_id": service.scope()[0]})
    assert len(qq.calls) == 2
    assert runtime.owner_contact.status_summary()["uncertain_requests"] == 1

    now[0] += 60.0
    qq.result = "verified"
    await runtime.heartbeat.tick(snapshot={"account_id": service.scope()[0]})
    assert len(qq.calls) == 2, "readback reconciliation must not send a duplicate message"
    assert runtime.owner_contact.status_summary()["uncertain_requests"] == 0
    assert runtime.owner_contact.get_commitment(comm.id).reminder_count == 2

    # Unbind QQ via real SocialService -> next reminder leaves explicit unavailable status with 0 new sends!
    service.unbind("qq")
    now[0] += 3700.0
    res_unbound = await runtime.heartbeat.tick(snapshot={"account_id": service.scope()[0]})
    assert any(item["status"] == "unavailable" for item in res_unbound["owner_contact"]["dispatched"])
    assert len(qq.calls) == 2 and len(wechat.calls) == 0

    # Verified WeChat owner confirmation completes the commitment even while QQ is unbound.
    wx_acct = service.connected("wechat")
    confirm = ingest_verified_owner_utterance(
        runtime,
        VerifiedOwnerUtterance(
            utterance_id="wx-done-1", channel="wechat", session_id="wx-thread",
            text="确认直播歌单已经完成了", at=now[0] + 30, owner_binding=wx_acct["binding"],
        ),
    )
    assert confirm.accepted and confirm.confirmed_commitment_ids == [comm.id]
    assert runtime.owner_contact.get_commitment(comm.id).status == "completed"
