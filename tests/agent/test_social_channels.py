"""Exercise the production social and single-use grant services with no platform traffic."""

import asyncio
import json

import httpx
import pytest

from tests.support.fake_comment_assignment import order
from tests.support.social_channels import Wire, direct, receive, set_access
from tests.support.social_channels import social_ready as social_ready
from tests.support.social_channels import social_studio as social_studio
from tuber_studio.agent.social.models import Decision, Send
from tuber_studio.agent.social.service import SocialService
from tuber_studio.core.social import Delivery, Inbound
from tuber_studio.persona.assets.meme_policy import CurationCommand, MemeGrant
from tuber_studio.persona.interaction import Interaction


async def test_callback_cursor_restart_and_unknown_delivery_are_idempotent(ready):
    state, s, wire, _ = ready
    wire.events = [direct()]
    assert (await s.callback("wire", {}, b"bad")).status == 403 and not s.overview().conversations
    await s.callback("wire", {}, b"ok")
    await s.sync("wire")
    (thread,) = s.overview().conversations
    (m,) = s.thread(thread.id).messages
    wire.result = "timeout"
    req = Send(request_id="my-action", text="等一下", reply_to=m.id, quote=True)
    await asyncio.gather(s.send(thread.id, req), s.send(thread.id, req))
    assert len(wire.calls) == 1 and wire.calls[0].context == {"token": "reply-secret"}
    replay = SocialService(state.runtime)
    await replay.sync("wire")
    assert wire.cursors == ["", "cursor-secret"]
    incoming, out = replay.thread(thread.id).messages
    assert out.state == "uncertain"
    with pytest.raises(ValueError):
        await replay.send(thread.id, req.model_copy(update={"request_id": "try-again"}))
    await replay.recheck(out.id)
    assert replay.thread(thread.id).messages[-1].state == "verified"
    assert len(wire.calls) == 1
    text = str(state.store.all("SELECT * FROM social_accounts")) + str(
        state.store.all("SELECT * FROM social_messages")
    )
    assert all(secret not in text for secret in ("server-secret", "reply-secret", "cursor-secret"))
    assert "server-secret" not in str(s.registry.list_health())


async def test_leave_mute_grant_change_and_target_swap_do_not_send(ready):
    _, s, wire, _ = ready
    key, source = receive(s, direct())
    room = Inbound(id="1", scope="group", peer="room", sender="visitor", mentioned=True, text="这边")
    other, another = receive(s, room)
    with pytest.raises(ValueError):
        await s.send(other, Send(request_id="1", reply_to=source, text="串了"))
    s.mute(other, True)
    with pytest.raises(ValueError):
        await s.send(other, Send(request_id="2", reply_to=another, text="别发"))
    s.mute(other, False)
    s.ingest(s.connected("wire"), [room.model_copy(update={"id": "leave", "kind": "left"})])
    assert s.thread(other).conversation.left
    wire.change = lambda: set_access(s, capabilities=["group"])
    await s.send(key, Send(request_id="3", reply_to=source, text="待发"))
    assert not wire.calls and s.thread(key).messages[-1].state == "rejected"
    with pytest.raises(ValueError):
        await s.send(key, Send(request_id="4", text="待发"))


async def test_nonmentions_silence_and_proactive_permission(ready):
    _, s, wire, _ = ready
    set_access(s, capabilities=["group", "mentions", "direct"])
    group = Inbound(id="1", scope="group", peer="room", sender="user", text="大家明天见")
    s.ingest(s.connected("wire"), [group])
    room = s.overview().conversations[0]
    assert room.state == "blocked" and not room.last_text
    key, mid = receive(s, direct())

    async def decide(payload):
        return Decision(action="silence")

    s.decide = decide
    await s.draft(key, mid)
    assert s.thread(key).messages[-1].state == "silent" and not wire.calls
    with pytest.raises(ValueError):
        await s.send(key, Send(request_id="1", text="我主动来的"))
    set_access(s)
    await s.send(key, Send(request_id="2", text="我主动来的"))
    assert len(wire.calls) == 1 and not wire.calls[0].reply_to


async def test_owner_assignment_reaches_existing_comment_ledger_and_returns_to_private_origin(ready):
    state, s, wire, adapter = ready
    key, _ = receive(s, direct())
    code = s.challenge(key).code
    s.ingest(s.connected("wire"), [direct("verify", code)])
    set_access(s, owner_commands=True)
    event = direct("order", order().message)
    _, mid = receive(s, event)
    await s.process(mid)
    await s.process(mid)
    s.ingest(s.connected("wire"), [event])
    assert len(adapter.sent) == 1 and adapter.sent[0][1] == "鸡蛋浮上来了！ @号主"
    assert len(wire.calls) == 1 and wire.calls[0].peer == "visitor" and wire.calls[0].reply_to == event.id
    assert s.thread(key).messages[-1].state == "verified"
    assert (
        state.store.one("SELECT resolved_status FROM operation_write_attempts")["resolved_status"]
        == "published"
    )


async def test_automatic_messages_follow_agenda_and_never_replay_history_after_authorization(
    ready, monkeypatch
):
    state, s, wire, _ = ready
    runtime = state.runtime
    set_access(s, mode="auto")
    calls = []

    async def decide(payload):
        calls.append(payload)
        return Decision(action="reply", text="昨天那场雨？")

    s.decide = decide
    runtime.operations.configure({"enabled": True}, account_id=s.scope()[0], character=runtime.character)
    monkeypatch.setattr(runtime.operations, "permits", lambda capability: False)
    key, stale = receive(s, direct("earlier").model_copy(update={"at": 1}))
    _, fresh = receive(s, direct("fresh", "那场雨"))
    s.tick()
    assert not s.work
    monkeypatch.setattr(runtime.operations, "permits", lambda capability: True)
    s.tick()
    await s.work["reply:wire"]
    assert s.message(stale)["state"] == "manual" and not wire.calls
    s.tick()
    await s.work["reply:wire"]
    assert [m.reply_to for m in wire.calls] == ["fresh"]
    assert "shared_memory" not in calls[0] and s.message(fresh)["state"] == "handled"
    assert s.thread(key).messages[-1].state == "verified"
    _, next_id = receive(s, direct("next", "晚上呢"))
    wire.change = lambda: runtime.operations.configure({"emergency": True})
    await s.process(next_id)
    assert len(wire.calls) == 1 and s.thread(key).messages[-1].state == "rejected"


async def test_outreach_can_end_or_leave_a_draft_and_disable_invalidates_access(ready):
    from tuber_studio.agent.social.models import Outreach

    _, s, wire, _ = ready
    key, _ = receive(s, direct())
    calls = []

    async def decide(payload):
        calls.append(payload)
        return (
            Decision(action="silence")
            if payload["outreach"] == "旧事"
            else Decision(action="reply", text="有消息啦")
        )

    s.decide = decide
    await s.outreach(key, Outreach(request_id="pass", reason="旧事"))
    assert s.thread(key).messages[-1].state == "silent"
    body = Outreach(request_id="draft", reason="有新消息")
    await s.outreach(key, body)
    await s.outreach(key, body)
    assert len(calls) == 2 and all("shared_memory" not in p for p in calls)
    draft = s.thread(key).messages[-1]
    assert draft.state == "draft" and not draft.reply_to and not wire.calls
    await s.send(key, Send(request_id="send", text=draft.text, draft_id=draft.id))
    assert len(wire.calls) == 1
    s.registry.set_enabled("wire", False)
    s.registry.set_enabled("wire", True)
    assert not s.policy().channels and s.account("wire")["state"] == "revoked"
    assert not s.account("wire")["token"]


async def test_owner_setting_uses_control_engine_without_authorizing_social_or_publication_changes(ready):
    state, s, wire, _ = ready
    key, _ = receive(s, direct())
    code = s.challenge(key).code
    s.ingest(s.connected("wire"), [direct("proof", code)])
    set_access(s, owner_commands=True)
    runtime = state.runtime
    text = "/设置 默认讲述配音速度（倍）=1.5"
    for event in (
        direct("quote", text).model_copy(update={"quote": "other"}),
        direct("other", text).model_copy(update={"sender": "other", "peer": "other"}),
        direct("group", text).model_copy(update={"scope": "group", "peer": "room", "mentioned": True}),
    ):
        _, mid = receive(s, event)
        await s.process(mid)
    assert runtime.remotion_skill.policy().default_narration_speed == 1.25 and not wire.calls
    _, mid = receive(s, direct("change", text))
    await s.process(mid)
    assert runtime.remotion_skill.policy().default_narration_speed == 1.5
    assert len(wire.calls) == 1 and "1.5" in wire.calls[0].text
    for n, target in enumerate(
        ("system.video.auto_publish_enabled", "system.social.mode", "system.plugin_toggle")
    ):
        _, mid = receive(s, direct("forbidden" + str(n), f"/设置 {target}=true"))
        await s.process(mid)
        assert "不能" in wire.calls[-1].text
    assert not runtime.remotion_skill.policy().auto_publish_enabled
    assert s.policy().channels["wire"].mode == "manual"


async def test_owner_setting_updates_workbench_and_reads_back_workbench_change(ready, studio, settings):
    state, s, wire, _ = ready
    app, _ = studio
    key, _ = receive(s, direct())
    s.ingest(s.connected("wire"), [direct("proof", s.challenge(key).code)])
    set_access(s, owner_commands=True)
    transport = state.operator_chat.transport
    stream = state.runtime.control_service.updates.events()
    assert "event: ready" in await anext(stream)
    observer = transport.subscribe_deliveries()
    command = "/设置 默认讲述配音速度（倍）"
    videos = "/api/v1/operations/videos"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + settings.admin_token},
        ) as api:
            _, mid = receive(s, direct("change", command + "=1.5"))
            await s.process(mid)
            chunk = await asyncio.wait_for(anext(stream), 2)
            assert "event: control_updated" in chunk
            data = json.loads(chunk.split("data: ", 1)[1].strip())
            assert observer.get_nowait() == {"event": "control_updated", "payload": data}
            assert data["scope"] == "persistent" and data["domains"] == ["system"]
            assert data["action"] == "applied" and "active_overrides" in data
            assert state.store.one("SELECT status FROM control_audit WHERE batch_id=?", (data["batch_id"],)) == {
                "status": "applied"
            }
            policy = (await api.get(videos)).raise_for_status().json()["policy"]
            assert policy["default_narration_speed"] == 1.5
            await s.process(mid)
            (await api.put(videos + "/policy", json={"default_narration_speed": 0.75})).raise_for_status()
            chunk = await asyncio.wait_for(anext(stream), 2)
            assert "event: control_updated" in chunk
            data = json.loads(chunk.split("data: ", 1)[1].strip())
            assert data["domains"] == ["system"] and data["action"] == "updated"
            assert observer.get_nowait() == {"event": "control_updated", "payload": data}
            _, query = receive(s, direct("read", command))
            await s.process(query)
            assert "0.75" in wire.calls[-1].text
            _, invalid = receive(s, direct("bad", command + "=999"))
            await s.process(invalid)
            assert state.runtime.remotion_skill.policy().default_narration_speed == 0.75
            assert observer.empty()
    finally:
        transport.unsubscribe_deliveries(observer)
        await stream.aclose()


@pytest.fixture
async def images(ready):
    state, s, wire, _ = ready
    await s.close()
    wire.image_mimes = ("image/png", "image/gif")
    wire.abilities = [*Wire.abilities, "gif_direct", "image_group"]
    await s.logout("wire")
    await s.login("wire", {})
    set_access(s, capabilities=wire.abilities)
    catalog = s.runtime.pets.catalog
    content = (s.runtime.settings.root / "assets/whale/cheerful.gif").read_bytes()
    asset = await catalog.register(
        s.runtime.character,
        content,
        title="开心",
        emotions=["cheerful"],
        source={"kind": "user_upload", "author": "fixture"},
        license={"name": "fixture"},
    )
    return s, wire, asset["asset_id"], content


async def test_social_image_scope_draft_receipt_and_cooldown(images, monkeypatch):
    s, wire, image, content = images
    key, mid = receive(s, direct(text="开心"))
    other, group = receive(
        s, direct().model_copy(update={"scope": "group", "peer": "room", "mentioned": True})
    )
    assert s.thread(other).media.mimes == ["image/png"]
    with pytest.raises(ValueError):
        await s.send(other, Send(request_id="wrong", reply_to=group, meme_id=image))
    with pytest.raises(ValueError):
        await s.send(key, Send(request_id="combo", reply_to=mid, meme_id=image, text="禁止拆分"))
    with pytest.raises(ValueError):
        await s.send(key, Send(request_id="url", reply_to=mid, meme_id="https://example.com/file.gif"))
    assert not wire.calls

    async def decide(payload):
        assert any(item["meme_id"] == image and "url" not in item for item in payload["memes"])
        return Decision(action="meme", meme_id=image, signals={"novelty": True})

    monkeypatch.setattr(s, "decide", decide)
    await s.draft(key, mid)
    draft = s.thread(key).messages[-1]
    assert draft.state == "draft" and draft.meme_id == image and draft.meme_url and not draft.text
    with monkeypatch.context() as override:
        override.setattr("tuber_studio.agent.social.media.ranked_candidates", lambda *args, **kwargs: [])
        assert [item.meme_id for item in s.thread(key).media.candidates] == [image]
    with pytest.raises(ValueError):
        await s.send(key, Send(request_id="replace", draft_id=draft.id, reply_to=mid, text="替换为文字"))
    request = Send(request_id="image", reply_to=mid, draft_id=draft.id, meme_id=image)
    await s.send(key, request)
    await s.send(key, request)
    (packet,) = wire.calls
    assert packet.image.content == content and not packet.text
    result = s.thread(key)
    assert result.messages[-1].meme_url == draft.meme_url and result.messages[-1].state == "verified"
    assert result.conversation.last_text == "［表情］"
    assert image not in {item.meme_id for item in result.media.candidates}
    (usage,) = s.runtime.pets.catalog.recent_usage(session_key=key)
    assert usage["asset_id"] == image and usage["channel"] == "wire"


async def test_media_restart_unknown_and_revoked_send(images, monkeypatch):
    s, wire, image, _ = images
    key, mid = receive(s, direct())
    req = Send(request_id="timeout", reply_to=mid, meme_id=image)
    wire.result = "timeout"
    await s.send(key, req)
    restart = SocialService(s.runtime)
    last = restart.thread(key).messages[-1]
    assert last.state == "uncertain" and last.meme_id == image
    await restart.send(key, req)
    with pytest.raises(ValueError):
        await restart.send(key, Send(request_id="fallback", reply_to=mid, text="补发"))
    assert not s.runtime.pets.catalog.recent_usage(session_key=key)

    async def readback(session, packet, receipt):
        assert packet.image.meme_id == image and not packet.image.content
        assert packet.image.sha256 == wire.calls[0].image.sha256
        return Delivery(state="verified", receipt="checked")

    monkeypatch.setattr(wire, "readback", readback)
    await restart.recheck(last.id)
    assert len(s.runtime.pets.catalog.recent_usage(session_key=key)) == 1
    _, mid = receive(restart, direct("next"))
    wire.change = lambda: set_access(restart)
    await restart.send(key, Send(request_id="revoked", reply_to=mid, meme_id=image))
    assert restart.thread(key).messages[-1].state == "rejected"
    assert not restart.thread(key).media.standalone and len(wire.calls) == 1


@pytest.mark.parametrize("state", ["rejected", "uncertain", "verified"])
async def test_automatic_image_never_adds_text_or_replays_event(images, monkeypatch, state):
    s, wire, image, content = images
    wire.result = state
    set_access(s, mode="auto", capabilities=wire.abilities)
    s.runtime.operations.configure({"enabled": True}, account_id=s.scope()[0], character=s.runtime.character)

    async def choose(payload):
        assert any(item["meme_id"] == image for item in payload["memes"])
        return Decision(action="meme", meme_id=image, signals={"novelty": True}, curation="save")

    monkeypatch.setattr(s, "decide", choose)
    event = direct(text="我今天很开心")
    key, mid = receive(s, event)
    await s.process(mid)
    assert receive(s, event) == (key, mid)
    await s.process(mid)
    (packet,) = wire.calls
    assert packet.image.content == content and not packet.text
    last = s.thread(key).messages[-1]
    assert last.state == state and last.meme_id == image and not last.text
    assert bool(s.runtime.pets.catalog.recent_usage(session_key=key)) == (state == "verified")
    role = s.runtime.character["id"]
    stored = next(item for item in s.runtime.pets.catalog.management(role) if item["asset_id"] == image)
    assert stored["curation"]["favorite"] == (state == "verified")
    assert stored["curation"]["uses"] == int(state == "verified")


async def test_private_meme_is_selected_and_delivered_only_to_the_bound_peer(images, monkeypatch):
    s, wire, _, _ = images
    key, mid = receive(s, direct(text="我们的礼物梗呢"))
    peer, other_mid = receive(s, direct("2").model_copy(update={"peer": "another", "sender": "another"}))
    role = s.runtime.character["id"]
    catalog = s.runtime.pets.catalog
    scope = dict(channel="wire", account_id="bot", character_id=role, session_key=key)
    content = (s.runtime.settings.root / "assets/whale/gift.gif").read_bytes()
    item = await catalog.register(
        role, content, title="我们的礼物梗", emotions=["cheerful"],
        source={"kind": "user_upload", "author": "fixture"}, license={"name": "fixture"},
        grant=MemeGrant(tier="private", usage_scope="interaction_only", **scope),
    )
    image = item["asset_id"]
    assert image not in {option.meme_id for option in s.thread(peer).media.candidates}
    with pytest.raises(ValueError):
        await s.send(peer, Send(request_id="cross", reply_to=other_mid, meme_id=image))

    async def decide(payload):
        assert image in {entry["meme_id"] for entry in payload["memes"]}
        return Decision(action="meme", meme_id=image, curation="save", signals={"desire": 0.8})

    monkeypatch.setattr(s, "decide", decide)
    await s.draft(key, mid)
    draft = s.thread(key).messages[-1]
    assert draft.meme_id == image and draft.meme_url
    wire.result = "timeout"
    await s.send(key, Send(request_id="origin", reply_to=mid, draft_id=draft.id, meme_id=image))
    pending = s.thread(key).messages[-1]
    assert pending.state == "uncertain" and not catalog.recent_usage(session_key=key)
    assert len(wire.calls) == 1 and wire.calls[0].image.content == content

    async def verify(session, packet, receipt):
        assert packet.id == wire.calls[0].id and packet.image.meme_id == image
        return Delivery(state="verified", receipt="verified-image")

    monkeypatch.setattr(wire, "readback", verify)
    restart = SocialService(s.runtime)
    await restart.recheck(pending.id)
    with pytest.raises(ValueError):
        await restart.recheck(pending.id)
    saved = next(row for row in catalog.management(role) if row["asset_id"] == image)
    assert saved["curation"]["favorite"] and saved["curation"]["uses"] == 1
    assert image not in {option.meme_id for option in restart.thread(peer).media.candidates}


@pytest.mark.parametrize("owner_override", [False, True])
async def test_archive_preserves_other_conversations_and_explicit_owner_choices(images, monkeypatch, owner_override):
    s, wire, image, _ = images
    role = s.runtime.character["id"]
    catalog = s.runtime.pets.catalog
    original, _ = receive(s, direct())
    for i in range(2):
        catalog.record_usage(
            image, character_id=role, account_id="bot", channel="wire", session_key=original,
            receipt_key=f"original-{i}", private=True,
        )
    key, mid = receive(s, direct("other", "开心呀").model_copy(update={"peer": "peer", "sender": "peer"}))

    async def decide(payload):
        entry = next(item for item in payload["memes"] if item["meme_id"] == image)
        assert entry["labels"]["favorite"] and "familiar_here" not in entry["labels"]
        assert not {"curation", "group", "uses", "reason", "session_key"}.intersection(entry["labels"])
        return Decision(action="meme", meme_id=image, curation="archive", signals={"novelty": True})

    monkeypatch.setattr(s, "decide", decide)
    await s.draft(key, mid)
    draft = s.thread(key).messages[-1]
    if owner_override:
        catalog.curate(image, CurationCommand(character_id=role, action="favorite", group="手工整理"))
    await s.send(key, Send(request_id="archive", reply_to=mid, draft_id=draft.id, meme_id=image))
    saved = next(row for row in catalog.management(role) if row["asset_id"] == image)["curation"]
    assert saved["uses"] == 3 and saved["favorite"] is owner_override
    assert saved["group"] == ("手工整理" if owner_override else "归档")
    assert len(wire.calls) == 1 and len(catalog.recent_usage(session_key=original)) == 2


async def test_gallery_revoke_during_send_blocks_before_transport(images):
    s, wire, image, _ = images
    key, mid = receive(s, direct())
    catalog = s.runtime.pets.catalog
    command = CurationCommand(character_id=s.runtime.character["id"], action="revoke")
    wire.change = lambda: catalog.curate(image, command)
    await s.send(key, Send(request_id="revoked", reply_to=mid, meme_id=image))
    assert not wire.calls and not catalog.recent_usage(session_key=key)
    assert s.thread(key).messages[-1].state == "rejected"


async def test_scoped_media_profile_is_rechecked_at_submission(images, monkeypatch):
    s, wire, image, _ = images
    calls = []

    def scoped(*, account_id, position):
        calls.append((account_id, position))
        return wire.visual_profile()

    monkeypatch.setattr(wire, "visual_profile_for", scoped, raising=False)
    key, mid = receive(s, direct())
    assert s.thread(key).media.standalone
    wire.change = lambda: setattr(wire, "image_mimes", ())
    await s.send(key, Send(request_id="expired", reply_to=mid, meme_id=image))
    assert not wire.calls and s.thread(key).messages[-1].state == "rejected"
    assert set(calls) == {("bot", "direct")}
    assert not s.thread(key).media.standalone


@pytest.mark.parametrize("state", ["verified", "uncertain", "rejected"])
async def test_pending_answer_is_settled_only_by_verified_delivery(ready, monkeypatch, state):
    _, s, wire, _ = ready
    key, mid = receive(s, direct(text="结果出来了吗？"))
    scope = dict(
        channel="wire", account=s.scope()[0], character=s.runtime.character["id"], thread=key, actor="visitor"
    )

    async def answer(payload):
        return Decision(action="reply", text="结果出来了", signals={"question": True, "resolved": True})

    monkeypatch.setattr(s, "decide", answer)
    await s.draft(key, mid)
    draft = s.thread(key).messages[-1]
    assert Interaction(s.store).context(**scope)["pending"]
    wire.result = state
    await s.send(key, Send(request_id=draft.id, draft_id=draft.id, reply_to=mid, text=draft.text))
    last = s.thread(key).messages[-1]
    assert last.state == state
    assert Interaction(s.store).context(**scope)["pending"] == (state != "verified")
    if state == "uncertain":
        restart = SocialService(s.runtime)
        assert Interaction(restart.store).context(**scope)["pending"]
        await restart.recheck(last.id)
        assert restart.message(last.id)["state"] == "verified"
        assert not Interaction(restart.store).context(**scope)["pending"]
    assert len(wire.calls) == 1


async def test_fault_letter_only_reaches_verified_owner_with_current_proactive_grant(ready):
    state, service, wire, adapter = ready
    char = state.runtime.character
    set_access(service, mode="auto")
    thread, _ = receive(service, direct())
    assert not service.notice_targets(char)
    code = service.challenge(thread).code
    service.ingest(service.connected("wire"), [direct("verify", code)])
    state.runtime.operations.configure({"enabled": True}, account_id=service.scope()[0], character=char)
    grant = service.notice_targets(char)["wire"]
    for _ in range(2):
        result = await service.notify_owner("wire", grant, "收件需要检查。", "fault-letter-123")
        assert result == "verified"
    assert len(wire.calls) == 1 and wire.calls[0].peer == "visitor" and not adapter.sent
    set_access(service, mode="auto", capabilities=["direct"])
    with pytest.raises(ValueError, match="授权已变化"):
        await service.notify_owner("wire", grant, "不要发送。", "fault-letter-124")
    assert len(wire.calls) == 1


@pytest.mark.parametrize("origin", ["system", "service", "unknown", "self"])
async def test_notice_cannot_enter_owner_command_reply_or_relationship(ready, origin, monkeypatch):
    state, s, wire, _ = ready
    e = Inbound.model_validate(direct(text="AQUA-123456").model_dump() | {"source_kind": origin})
    monkeypatch.setattr(s, "prove", lambda *args: pytest.fail("notice cannot verify an owner"))
    monkeypatch.setattr(s, "observe_incoming", lambda *args: pytest.fail("notice cannot change relationships"))
    thread, mid = receive(s, e)
    receive(s, e)
    restored = SocialService(state.runtime)
    (msg,) = restored.thread(thread).messages
    assert msg.source_kind == origin and msg.state == "blocked" and not msg.shareable and not msg.text
    assert not restored.pending()
    with pytest.raises(ValueError):
        await restored.send(thread, Send(request_id="notice-reply", text="no", reply_to=mid))
    assert not wire.calls
    with monkeypatch.context() as patch:
        patch.setattr(s, "observe_incoming", lambda *args: None)
        receive(s, direct("second", "平台系统通知"))
    assert [i.source_kind for i in s.thread(thread).messages] == [origin, "user"]


def test_group_sender_and_membership_are_distinct():
    event = Inbound(id="e", scope="group", peer="room", sender="sender", text="收到")
    assert event.source_kind == "group"
    assert Inbound(id="m", kind="joined", scope="group", peer="room", sender="sender").source_kind == "system"
    with pytest.raises(ValueError):
        Inbound.model_validate(event.model_dump() | {"source_kind": "user"})
