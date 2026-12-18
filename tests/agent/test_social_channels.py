"""Exercise the production social and single-use grant services with no platform traffic."""

import asyncio
import time

import pytest

from tests.support.fake_comment_assignment import Channel, bind_studio, order
from tuber_studio.agent.social.models import Decision, Send, SocialAccess, Update
from tuber_studio.agent.social.service import SocialService
from tuber_studio.app import create_app
from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.social import Batch, Delivery, Inbound, Login, SocialAdapter, SocialProfile, Webhook


class Wire(SocialAdapter):
    meta = PluginMeta(id="wire", name="测试", domain="channel", capabilities=["social"])
    abilities = [
        "direct",
        "group",
        "mentions",
        "unmentioned",
        "quote",
        "mention_send",
        "proactive_direct",
        "readback",
    ]

    def __init__(self):
        self.calls = []
        self.events = []
        self.cursors = []
        self.change = None
        self.result = "verified"

    def social_profile(self):
        return SocialProfile(
            id="wire",
            name="测试",
            platform="wire",
            capabilities=self.abilities,
            description="本地",
            webhook=True,
        )

    async def login(self, fields, session):
        return Login(
            state="connected",
            account_id="bot",
            session={"token": "server-secret"},
            capabilities=self.abilities,
        )

    async def callback(self, session, headers, body):
        return Webhook(events=self.events, status=200) if body == b"ok" else Webhook(status=403)

    async def poll(self, session, cursor):
        assert session == {"token": "server-secret"}
        self.cursors.append(cursor)
        return Batch(events=self.events, cursor="cursor-secret")

    async def send(self, session, message, before_send):
        if self.change:
            self.change()
        before_send()
        self.calls.append(message)
        if self.result == "timeout":
            raise TimeoutError("server-secret")
        return Delivery(state=self.result, receipt="receipt" if self.result == "verified" else "")

    async def readback(self, session, message, receipt):
        assert message == self.calls[-1]
        return Delivery(state="verified", receipt="receipt")


def set_access(s, **kwargs):
    policy = s.policy()
    policy.channels["wire"] = SocialAccess(capabilities=kwargs.pop("capabilities", Wire.abilities), **kwargs)
    s.save_policy(Update(revision=s.revision(), policy=policy))


@pytest.fixture
async def ready(settings, monkeypatch):
    adapter = Channel()
    state = create_app(settings, adapter=adapter).state
    await state.runtime.open()
    bind_studio(state, adapter, monkeypatch)
    s = state.runtime.social
    wire = Wire()
    s.registry.register(wire)
    await s.login("wire", {})
    set_access(s)
    try:
        yield state, s, wire, adapter
    finally:
        await s.close()
        await state.browsing.close()
        await state.runtime.close()
        await adapter.close()
        state.store.close()


def direct(key="1", text="啊？"):
    return Inbound(
        id=key,
        scope="direct",
        peer="visitor",
        sender="visitor",
        text=text,
        at=time.time(),
        context={"token": "reply-secret"},
    )


def receive(s, event):
    s.ingest(s.connected("wire"), [event])
    thread = next(item for item in s.overview().conversations if item.peer == event.peer)
    row = s.store.one(
        "SELECT id FROM social_messages WHERE thread=? AND direction='in' AND wire_id=?",
        (thread.id, event.id),
    )
    return thread.id, row["id"]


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
