"""Exercise the production social and single-use grant services with no platform traffic."""

import asyncio
import json
from datetime import UTC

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


async def test_social_contact_gap_is_current_sender_and_current_thread_only(ready):
    import time

    _, s, _, _ = ready
    now = time.time()
    def group(key, sender, peer, at):
        return Inbound(id=key, scope="group", peer=peer, sender=sender, name="同名", mentioned=True, text="你好", at=at)

    receive(s, group("old", "one", "room", now - 3 * 86400))
    receive(s, group("other-sender", "two", "room", now - 100))
    receive(s, group("other-room", "one", "other", now - 50))
    key, mid = receive(s, group("new", "one", "room", now))
    t, a = s.conversation(key)
    payload, audit = s.context(t, a, s.message(mid))
    assert "上次收到对方发言为3天" in payload["contact_recency"]
    s.check_audit(t, a, audit)
    s.runtime.daily_memory.set_preference((s.scope()[0], s.runtime.character["id"], s.runtime.character["version"]), False)
    with pytest.raises(ValueError, match="授权已变化"):
        s.check_audit(t, a, audit)
    assert "contact_recency" not in s.context(t, a, s.message(mid))[0]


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


async def test_owner_authorization_separated_permissions_overrides_restart_and_proactive_delivery(ready):
    import time as _time

    from tuber_studio.agent.social.models import (
        SocialOverrideValues,
        SocialTemporaryOverrideRequest,
        Update,
    )
    from tuber_studio.core.control_plane import ControlBatch, ControlOp
    from tuber_studio.core.social import ProactiveDeliveryRequest

    state, s, wire, _ = ready
    key, _ = receive(s, direct("hi", "你好"))
    code = s.challenge(key).code
    s.ingest(s.connected("wire"), [direct("proof", code)])

    # Separated permissions start off until explicitly granted.
    auth0 = s.owner_authorization()
    assert auth0.preferred_contact_channel == "" and not auth0.studio_incoming_calls
    grant0 = next(c for c in auth0.channels if c.channel == "wire")
    assert grant0.owner_uid == "visitor" and grant0.thread_id == key
    assert grant0.permissions.chat and grant0.permissions.proactive_chat
    assert not grant0.permissions.delegation
    assert not grant0.permissions.high_risk_confirmation
    assert not grant0.permissions.media
    assert not grant0.permissions.incoming_calls
    assert not grant0.permissions.realtime_call

    # Verified DM event subscription receives only verified owner DMs.
    seen_dms = []
    s.subscribe_verified_dm(seen_dms.append)
    receive(s, direct("owner-dm", "晚点提醒我"))
    receive(s, Inbound(id="other-dm", scope="direct", peer="stranger", sender="stranger", text="路人"))
    receive(s, Inbound(id="grp-msg", scope="group", peer="room", sender="visitor", mentioned=True, text="群聊"))
    assert len(seen_dms) == 1 and seen_dms[0].text == "晚点提醒我" and seen_dms[0].thread_id == key

    # Grant studio_incoming_calls & preferred_contact_channel via ControlService & policy.
    controls = state.runtime.control_service
    batch = ControlBatch(
        scope="session",
        ops=[ControlOp(domain="system", target="system.social.preferred_contact_channel", value="wire")],
    )
    receipt = await controls.apply_t0(batch, request_id="pref-session-1")
    assert receipt.status == "applied"
    assert s.effective_policy().preferred_contact_channel == "wire"
    assert s.policy().preferred_contact_channel == ""
    assert controls.overrides("system")["overrides"]["system"]["active"] is True

    # Temporary override survives restart while unexpired, and revokes/expires cleanly.
    ov = s.set_temporary_override(
        SocialTemporaryOverrideRequest(
            channel="wire",
            overrides=SocialOverrideValues(owner_commands=True, approval_confirmations=True, incoming_calls=True),
            duration_minutes=30,
            reason="临时演练",
        )
    )
    restarted = SocialService(state.runtime)
    auth1 = restarted.owner_authorization()
    grant1 = next(c for c in auth1.channels if c.channel == "wire")
    assert auth1.preferred_contact_channel == "wire"
    assert grant1.permissions.delegation and grant1.permissions.high_risk_confirmation and grant1.permissions.incoming_calls
    assert grant1.override_active and grant1.override_expires_at is not None

    # Proactive delivery interface resolves preferred channel, deduplicates, and checks expiry & binding.
    expired_req = ProactiveDeliveryRequest(
        request_id="pro-exp", reason="过期提醒", text="太晚了", expires_at=_time.time() - 5
    )
    with pytest.raises(ValueError, match="过期"):
        await restarted.deliver_proactive(expired_req)

    # Proactive delivery requires autonomous operations active (respects pause/emergency).
    ok_req = ProactiveDeliveryRequest(
        request_id="pro-1",
        reason="约定回访",
        matter_id="promise-42",
        task_source="contact_scheduler",
        text="约定时间到啦",
        expires_at=_time.time() + 300,
        expected_binding=grant1.binding,
        expected_epoch=grant1.epoch,
    )
    with pytest.raises(ValueError, match="自主运营已停止"):
        await restarted.deliver_proactive(ok_req)
    state.runtime.operations.configure({"enabled": True}, account_id=restarted.scope()[0], character=state.runtime.character)
    delivered = await restarted.deliver_proactive(ok_req)
    assert delivered.state == "verified" and delivered.channel == "wire" and delivered.thread_id == key
    assert delivered.matter_id == "promise-42" and len(wire.calls) == 1
    # Idempotent replay with same request_id does not send twice.
    replayed = await restarted.deliver_proactive(ok_req)
    assert replayed.message_id == delivered.message_id and len(wire.calls) == 1

    # Simulate expiry of temporary override in SQLite -> automatically stops applying.
    state.store.execute("UPDATE social_permission_overrides SET expires_at=? WHERE id=?", (_time.time() - 1, ov.id))
    auth2 = restarted.owner_authorization()
    grant2 = next(c for c in auth2.channels if c.channel == "wire")
    assert not grant2.permissions.delegation and not grant2.permissions.high_risk_confirmation

    # Unbind invalidates preferred_contact_channel, owner_endpoints, and all channel overrides.
    restarted.unbind("wire")
    assert not restarted.owner_endpoints(state.runtime.character)
    assert not restarted.effective_policy().preferred_contact_channel
    with pytest.raises(ValueError):
        await restarted.deliver_proactive(
            ProactiveDeliveryRequest(request_id="pro-2", reason="解绑后", text="不应发出")
        )
    assert len(wire.calls) == 1

    # T2 social fields stay blocked even via ControlService.
    t2_preview = controls.preview(
        ControlBatch(
            scope="persistent",
            ops=[ControlOp(domain="system", target="system.social.studio_incoming_calls", value=True)],
        )
    )
    assert not t2_preview.executable_ops and len(t2_preview.blocked_t2_ops) == 1

    # Direct admin policy save updates studio_incoming_calls cleanly for F.
    pol = restarted.policy()
    pol.studio_incoming_calls = True
    restarted.save_policy(Update(revision=restarted.revision(), policy=pol))
    assert restarted.owner_authorization().studio_incoming_calls is True


async def test_unified_approvals_telegram_buttons_qq_codes_concurrency_expiry_and_anti_bypass(ready):
    import re as _re
    import time as _time

    from tuber_studio.agent.chat.control_cards import _confirmation_card_data, project_control_turn
    from tuber_studio.agent.social.models import SocialAccess, Update
    from tuber_studio.core.control_plane import ControlBatch, ControlOp
    from tuber_studio.core.plugins import PluginMeta
    from tuber_studio.core.social import Inbound, Login, SocialAdapter, SocialProfile

    state, s, wire, _ = ready

    class FakeTelegram(SocialAdapter):
        meta = PluginMeta(id="tg_sim", name="Telegram 模拟", domain="channel", capabilities=["social"])
        caps_list = ["direct", "group", "proactive_direct", "inline_buttons", "quote"]

        def __init__(self):
            self.sent = []
            self.acked = []

        def social_profile(self):
            return SocialProfile(
                id=self.meta.id,
                name=self.meta.name,
                platform=self.meta.id,
                description="模拟",
                capabilities=self.caps_list,
                webhook=True,
            )

        async def login(self, fields, session):
            return Login(state="connected", session={"ok": True}, account_id="tg-bot", capabilities=self.caps_list)

        async def send(self, session, message, before_send):
            before_send()
            self.sent.append(message)
            return Delivery(state="verified", receipt=f"tg-{len(self.sent)}")

        async def answer_callback(self, session, callback_query_id, text=""):
            self.acked.append((callback_query_id, text))

    tg = FakeTelegram()
    s.registry.register(tg)
    await s.login("tg_sim", {})

    # Verify owner on both wire (reply code) and tg_sim (inline buttons).
    wire_thread, _ = receive(s, direct("w0", "hi"))
    s.ingest(s.connected("wire"), [direct("w-code", s.challenge(wire_thread).code)])
    s.ingest(s.connected("tg_sim"), [Inbound(id="t0", scope="direct", peer="tg-owner", sender="tg-owner", text="hi", at=_time.time())])
    tg_thread = next(c.id for c in s.overview().conversations if c.channel == "tg_sim")
    # Enable direct first so challenge is permitted
    pol = s.policy()
    pol.channels["tg_sim"] = SocialAccess(capabilities=tg.caps_list)
    s.save_policy(Update(revision=s.revision(), policy=pol))
    s.ingest(s.connected("tg_sim"), [Inbound(id="t-code", scope="direct", peer="tg-owner", sender="tg-owner", text=s.challenge(tg_thread).code, at=_time.time())])

    # Grant approval_confirmations on both channels
    pol = s.policy()
    pol.channels["wire"] = SocialAccess(capabilities=Wire.abilities, approval_confirmations=True)
    pol.channels["tg_sim"] = SocialAccess(capabilities=tg.caps_list, approval_confirmations=True)
    s.save_policy(Update(revision=s.revision(), policy=pol))

    controls = state.runtime.control_service

    # 1. Stage a T1 control batch (operations.automation.start)
    req_id = "11111111-1111-4111-8111-111111111111"
    t1_batch = ControlBatch(
        scope="session",
        ops=[ControlOp(domain="operations", target="automation.start", value=True)],
    )
    preview = await controls.stage(req_id, t1_batch, ttl_seconds=600)
    assert preview.max_risk_tier == "T1" and preview.preview_version and preview.expires_at
    chat_card = {"card": {"type": "control_confirmation", "data": _confirmation_card_data(preview, request_id=req_id)}}
    assert chat_card["card"]["data"]["preview_version"] == preview.preview_version
    assert chat_card["card"]["data"]["expires_at"] == preview.expires_at

    # Dispatch to Telegram (buttons) and wire (reply code)
    tg_disp = await s.dispatch_approval(req_id, channel="tg_sim")
    wire_disp = await s.dispatch_approval(req_id, channel="wire")
    assert tg_disp.delivery_method == "inline_buttons" and tg_disp.preview_version == preview.preview_version
    assert wire_disp.delivery_method == "reply_code" and wire_disp.preview_version == preview.preview_version
    assert preview.preview_version[:12] in tg.sent[-1].text
    assert preview.preview_version[:12] in wire.calls[-1].text
    assert "T1" in tg.sent[-1].text and "仅本次有效" in tg.sent[-1].text

    approve_btn = tg.sent[-1].buttons[0][0].callback_data
    code_match = _re.search(r"CONFIRM-[A-F0-9]+", wire.calls[-1].text)
    assert code_match is not None
    confirm_code = code_match.group(0)

    # Anti-bypass: forwarded code, quoted code, unauthorized group chat, and wrong sender CANNOT approve!
    for bad_event in (
        direct("fwd-code", confirm_code).model_copy(update={"forwarded": True}),
        direct("quote-code", confirm_code).model_copy(update={"quote": "orig"}),
        Inbound(id="grp-code", scope="group", peer="room", sender="visitor", mentioned=True, text=confirm_code, at=_time.time()),
        Inbound(id="stranger-code", scope="direct", peer="stranger", sender="stranger", text=confirm_code, at=_time.time()),
    ):
        _, bad_mid = receive(s, bad_event)
        await s.process(bad_mid)
    assert not state.runtime.operations.policy()["enabled"]

    # Unauthorized group callback button CANNOT approve!
    grp_cb = Inbound(
        id="cb-grp", kind="callback", scope="group", peer="room", sender="tg-owner",
        callback_data=approve_btn, callback_query_id="q-grp", at=_time.time(),
    )
    ok_grp, _ = await s.handle_approval_callback(s.connected("tg_sim"), grp_cb)
    assert not ok_grp and not state.runtime.operations.policy()["enabled"]

    # Concurrent double-click on Telegram button executes EXACTLY ONCE!
    cb1 = Inbound(
        id="cb-1", kind="callback", scope="direct", peer="tg-owner", sender="tg-owner",
        callback_data=approve_btn, callback_query_id="q-1", at=_time.time(),
    )
    cb2 = Inbound(
        id="cb-2", kind="callback", scope="direct", peer="tg-owner", sender="tg-owner",
        callback_data=approve_btn, callback_query_id="q-2", at=_time.time(),
    )
    results = await asyncio.gather(
        s.handle_approval_callback(s.connected("tg_sim"), cb1),
        s.handle_approval_callback(s.connected("tg_sim"), cb2),
    )
    assert sorted(r[0] for r in results) == [False, True]
    assert state.runtime.operations.policy()["enabled"] is True
    assert len(state.store.all("SELECT * FROM control_audit WHERE request_id=?", (req_id,))) == 1

    # Studio Chat card projection immediately reflects applied control_receipt!
    projected = project_control_turn(controls, req_id, chat_card)
    assert projected["card"]["type"] == "control_receipt"

    # Replaying the QQ reply code for the already-applied request cannot re-execute!
    _, replay_mid = receive(s, direct("late-code", confirm_code))
    await s.process(replay_mid)
    assert len(state.store.all("SELECT * FROM control_audit WHERE request_id=?", (req_id,))) == 1

    # 2. Expired button cannot execute!
    state.runtime.operations.configure({"enabled": False}, account_id=s.scope()[0], character=state.runtime.character)
    req_exp = "22222222-2222-4222-8222-222222222222"
    await controls.stage(req_exp, t1_batch, ttl_seconds=60)
    disp_exp = await s.dispatch_approval(req_exp, channel="tg_sim")
    exp_btn = tg.sent[-1].buttons[0][0].callback_data
    state.store.execute("UPDATE social_approval_grants SET expires_at=? WHERE id=?", (_time.time() - 5, disp_exp.grant_id))
    ok_exp, msg_exp = await s.handle_approval_callback(
        s.connected("tg_sim"),
        Inbound(id="cb-exp", kind="callback", scope="direct", peer="tg-owner", sender="tg-owner", callback_data=exp_btn, callback_query_id="q-exp", at=_time.time()),
    )
    assert not ok_exp and "过期" in msg_exp
    assert not state.runtime.operations.policy()["enabled"]

    # 3. T2 operation can NEVER be dispatched for external confirmation!
    req_t2 = "33333333-3333-4333-8333-333333333333"
    t2_batch = ControlBatch(
        scope="persistent",
        ops=[ControlOp(domain="operations", target="browsing.top_level_auto_publish", value=True)],
    )
    await controls.stage(req_t2, t2_batch)
    with pytest.raises(ValueError, match="T2"):
        await s.dispatch_approval(req_t2, channel="tg_sim")


async def test_qq_open_platform_simulator_delegates_bilibili_comment_with_at_me_and_reports_real_status(ready, monkeypatch):
    import time as _time

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from tuber_studio.agent.social.models import SocialAccess, Update
    from tuber_studio.core.errors import PublishUncertain
    from tuber_studio.infra.platforms.qq import QQChannel
    from tuber_studio.infra.platforms.qq import webhook as qq_webhook

    state, s, _, bili_adapter = ready
    qq_secret = "qq-sim-secret-1234"
    qq_app = "app-9001"
    qq_sent = []
    stamp = str(int(_time.time()))
    monkeypatch.setattr(qq_webhook.time, "time", lambda: int(stamp))

    def qq_http(request):
        if request.url.path == "/app/getAppAccessToken":
            return httpx.Response(200, json={"access_token": "tok-1"})
        if request.url.path == "/users/@me":
            return httpx.Response(200, json={"id": "qq-bot-1", "username": "AquaQQ", "bot": True})
        if request.url.path.endswith("/messages"):
            body = json.loads(request.content)
            qq_sent.append((request.url.path, body))
            return httpx.Response(200, json={"id": f"qq-out-{len(qq_sent)}", "timestamp": "2026-12-21T16:30:00+08:00"})
        return httpx.Response(404, json={})

    def sign_qq(payload):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        sig = Ed25519PrivateKey.from_private_bytes((qq_secret.encode() * 32)[:32]).sign(stamp.encode() + raw)
        return {
            "X-Bot-Appid": qq_app,
            "X-Signature-Timestamp": stamp,
            "X-Signature-Ed25519": sig.hex(),
        }, raw

    def qq_c2c(msg_id, text):
        from datetime import datetime

        return {
            "op": 0,
            "t": "C2C_MESSAGE_CREATE",
            "d": {
                "id": msg_id,
                "author": {"user_openid": "qq-owner-openid"},
                "content": text,
                "timestamp": datetime.now(UTC).isoformat(),
                "message_type": 0,
                "message_scene": {"ext": [f"msg_idx={msg_id}"]},
            },
        }

    # Replace registered qq channel with simulated QQChannel
    qq_plugin = QQChannel(httpx.MockTransport(qq_http))
    s.registry._plugins["qq"] = qq_plugin
    await s.login("qq", {"app_id": qq_app, "secret": qq_secret})
    pol = s.policy()
    pol.channels["qq"] = SocialAccess(capabilities=["direct", "proactive_direct"])
    s.save_policy(Update(revision=s.revision(), policy=pol))

    # Verify owner identity via signed QQ webhook
    await s.callback("qq", *sign_qq(qq_c2c("m-hello", "你好")))
    qq_thread = next(c.id for c in s.overview().conversations if c.channel == "qq")
    challenge = s.challenge(qq_thread).code
    await s.callback("qq", *sign_qq(qq_c2c("m-proof", challenge)))
    pol = s.policy()
    pol.channels["qq"] = SocialAccess(capabilities=["direct", "proactive_direct"], owner_commands=True)
    s.save_policy(Update(revision=s.revision(), policy=pol))

    # Long-term auto-publish is OFF and must stay OFF!
    assert not state.browsing.operations.policy()["enabled"]
    assert not state.browsing.policy()["top_level_auto_publish"]

    # 1. Verified owner in QQ delegates Bilibili comment with @我
    order_text = order().message
    await s.callback("qq", *sign_qq(qq_c2c("m-order-1", order_text)))
    mid1 = s.store.one("SELECT id FROM social_messages WHERE thread=? AND wire_id='m-order-1'", (qq_thread,))["id"]
    await s.process(mid1)
    assert len(bili_adapter.sent) == 1
    assert bili_adapter.sent[0][1] == "鸡蛋浮上来了！ @号主"
    assert bili_adapter.sent[0][0]["mentions"][0]["uid"] == "20"
    assert len(qq_sent) == 1 and "评论已收到平台回执" in qq_sent[-1][1]["content"]
    assert not state.browsing.operations.policy()["enabled"]
    assert not state.browsing.policy()["top_level_auto_publish"]

    # 2. Uncertain Bilibili submission MUST report待核对 in QQ, never claiming success!
    bili_adapter.failure = PublishUncertain("timeout")
    bili_adapter.confirmed = False
    order_uncertain = "去 https://www.bilibili.com/video/BV1xx411c7mD/#reply42 下回复「稍后核对」 @我"
    await s.callback("qq", *sign_qq(qq_c2c("m-order-2", order_uncertain)))
    mid2 = s.store.one("SELECT id FROM social_messages WHERE thread=? AND wire_id='m-order-2'", (qq_thread,))["id"]
    await s.process(mid2)
    assert len(qq_sent) == 2
    reply_uncertain = qq_sent[-1][1]["content"]
    assert "待核对" in reply_uncertain
    assert "已收到平台回执" not in reply_uncertain and "成功" not in reply_uncertain


async def test_direct_recall_separate_from_private_sharing_and_revocable(ready):
    from tuber_studio.persona.memory.association import RecallRequest

    state, service, wire, _ = ready
    key, mid = receive(service, direct(text="封面什么颜色？"))
    char = state.runtime.character
    note = "观星手册是琥珀色"
    state.runtime.unified_memory.add_memory(note, character_id=char["id"], scope="public")
    state.runtime.unified_memory.add_memory("私密笔记观星手册", character_id=char["id"], scope="owner")
    calls = []

    async def decide(payload):
        calls.append(json.dumps(payload, ensure_ascii=False))
        if len(calls) == 1:
            assert payload.get("may_recall_public_memory")
            return RecallRequest(action="recall_public_memory", query="观星手册")
        assert not payload.get("may_recall_public_memory")
        return Decision(action="reply", text="琥珀色。", signals={"question": True})

    service.decide = decide
    await service.draft(key, mid)
    assert len(calls) == 2 and note in calls[1] and "私密笔记" not in calls[1]
    draft = service.thread(key).messages[-1]
    state.runtime.daily_memory.set_preference(state.runtime.memory_organizer.scope(), False)
    with pytest.raises(ValueError):
        await service.send(key, Send(request_id="guard", draft_id=draft.id, reply_to=mid, text=draft.text))
    assert not wire.calls
